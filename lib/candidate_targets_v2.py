"""From one strategy config (a rendered grid candidate) to its target weights.

Backtests, checks and live trading all build targets here, so they cannot drift apart.
"""
from __future__ import annotations

import copy
import itertools
import json
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from lib.backtest_engine_v2 import apply_observed_universe_policy_v2, funding_usage_starts_v2
from lib.dataframes import read_wide_frames_from_cache
from lib.feature_graph_v2 import (
    FeatureFrameCache, feature_input_names, referenced_markets_for_feature_specs, required_source_columns_for_feature_specs,
    select_feature_input_frames,
)
from lib.features_v2 import SUPPORTED_SOURCE_COLUMNS, build_feature_frames_from_cache
from lib.market_scores_v2 import build_market_score_frame, required_markets_for_market_score_spec
from lib.performance_v2 import trim_frames_to_first_weight
from lib.spec_io import (
    load_feature_specs_from_payload,
    load_market_score_spec,
    load_market_score_spec_from_payload,
    load_strategy_sleeves_from_payload,
    load_universe_spec_from_payload,
    load_weight_spec_from_payload,
)
from lib.universe_v2 import build_universe_mask_v2, holding_selection_start, validate_holding_selection_config
from lib.weights_v2 import (
    build_weight_frame_v2, combine_strategy_sleeve_frames, is_change_only_weight_output, to_change_only_target_frame,
)


def _render_value(template: Any, context: dict[str, Any]) -> Any:
    if isinstance(template, dict):
        return {key: _render_value(value, context) for key, value in template.items()}
    if isinstance(template, list):
        return [_render_value(value, context) for value in template]
    if isinstance(template, str):
        if template.startswith("{") and template.endswith("}") and template.count("{") == 1 and template.count("}") == 1:
            key = template[1:-1]
            if key in context:
                return context[key]
        return template.format(**context)
    return template


def _render_backtest_payload(config: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    if "backtest_spec_template" in config and "vectorbt_spec_template" in config:
        raise ValueError("Use either backtest_spec_template or vectorbt_spec_template, not both")
    return _render_value(config.get("backtest_spec_template", config.get("vectorbt_spec_template", {})), context)


def load_static_market_score_spec(config: dict[str, Any]) -> Any:
    path = config.get("market_scores_spec_json")
    return load_market_score_spec(Path(str(path))) if path else None


@dataclass(frozen=True)
class RenderedCandidate:
    """One grid candidate with every spec template of the config filled in."""

    run_name: str
    context: dict[str, Any]
    universe: dict[str, Any]
    weight: Any
    backtest: dict[str, Any]
    market_scores: Any
    market_score_spec: Any
    weight_market_scores: Any
    weight_market_score_spec: Any
    preselection: dict | None
    data_usage_starts: dict


def render_candidate(
    config: dict[str, Any],
    combo: dict[str, Any],
    source_cache_dir: Path,
    *,
    static_market_score_spec: Any = None,
    preselection: dict | None = None,
) -> RenderedCandidate:
    """The specs of one candidate. Grid, walk-forward, PBO, SPA and live targets all read them here."""
    context = {**combo, "run_name": config["run_name_template"].format(**combo)}

    def render(name: str) -> Any:
        return _render_value(config[name], context) if config.get(name) is not None else None

    market_scores = render("market_scores_spec_template")
    weight_market_scores = render("weight_market_scores_spec_template")
    backtest = _render_backtest_payload(config, context)
    return RenderedCandidate(
        run_name=context["run_name"],
        context=context,
        universe=_preselected_universe_payload(_render_value(config["universe_spec_template"], context), preselection),
        weight=_render_value(config["weight_spec_template"], context),
        backtest=backtest,
        market_scores=market_scores,
        market_score_spec=(
            load_market_score_spec_from_payload(market_scores) if market_scores is not None
            else static_market_score_spec),
        weight_market_scores=weight_market_scores,
        weight_market_score_spec=(
            load_market_score_spec_from_payload(weight_market_scores) if weight_market_scores is not None else None),
        preselection=preselection,
        data_usage_starts=funding_usage_starts_v2(source_cache_dir, backtest),
    )


def _grid_combinations(grid: dict[str, list[Any]]) -> list[dict[str, Any]]:
    if not grid:
        return [{}]
    keys = list(grid.keys())
    values = [grid[key] for key in keys]
    return [dict(zip(keys, combo)) for combo in itertools.product(*values)]


def _passes_constraints(combo: dict[str, Any], constraints: list[str]) -> bool:
    if not constraints:
        return True
    safe_globals = {"__builtins__": {}}
    safe_locals = dict(combo)
    for constraint in constraints:
        if not bool(eval(constraint, safe_globals, safe_locals)):
            return False
    return True


def _canonical_payload_key(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _strategy_sleeve_payload_parts(weight_payload: Any) -> list[tuple[dict | None, dict]]:
    """(universe payload or None, weight payload) per sleeve, or the payload itself."""
    sleeves = load_strategy_sleeves_from_payload(weight_payload)
    if sleeves is None:
        return [(None, weight_payload)]
    return [(sleeve["universe_spec"], sleeve["weight_spec"]) for sleeve in sleeves]


def _config_uses_strategy_sleeves(config, combinations) -> bool:
    try:
        return any(
            load_strategy_sleeves_from_payload(_render_value(
                config["weight_spec_template"],
                {**combo, "run_name": config["run_name_template"].format(**combo)})) is not None
            for combo in combinations)
    except (ValueError, KeyError, TypeError):
        return False


def _needed_feature_names(config, combinations, static_market_score_spec, *, candidate_inputs: bool) -> set[str] | None:
    """Names any candidate's universe, weights, scores or backtest may read.

    Every string of the rendered specs is collected, with parsed defaults, so
    the set also holds words that are not features. candidate_inputs adds what
    feature_spec_template reads from the shared features. trade_price always
    stays: minimum age and listing checks read it without naming it.
    None means the payloads could not be parsed, so callers keep everything.
    """
    needed = {"trade_price"}

    def collect(value):
        if isinstance(value, str):
            needed.add(value)
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)

    if static_market_score_spec is not None:
        collect(asdict(static_market_score_spec))
    try:
        for combo in combinations:
            context = {**combo, "run_name": config["run_name_template"].format(**combo)}
            collect(_render_value(config["universe_spec_template"], context))
            weight_payload = _render_value(config["weight_spec_template"], context)
            for universe_payload, sleeve_weight in _strategy_sleeve_payload_parts(weight_payload):
                if universe_payload is not None:
                    collect(universe_payload)
                collect(asdict(load_weight_spec_from_payload(sleeve_weight)))
            collect(_render_backtest_payload(config, context))
            if candidate_inputs:
                payload = _render_value(config.get("feature_spec_template") or [], context)
                needed |= feature_input_names(load_feature_specs_from_payload(payload))
            for key in ("market_scores_spec_template", "weight_market_scores_spec_template"):
                if config.get(key) is not None:
                    collect(asdict(load_market_score_spec_from_payload(_render_value(config[key], context))))
    except (ValueError, KeyError, TypeError, AttributeError):
        # Projection is optional. Preserve the normal candidate error/reporting
        # path rather than failing early while planning memory retention.
        return None
    return needed


class CandidateFeatureBuilder:
    """Feature frames for one candidate, prepared the way the grid prepares them.

    With shared_feature_spec_template, shared features are built once per
    data-usage policy; a candidate's feature_spec_template is built on top.
    Without shared features each call builds the candidate's full feature set
    (nothing is cached across candidates here). Either way only the frames some
    candidate reads are kept, and the rest are dropped while building. Used by
    the grid, walk-forward, PBO and SPA.
    """

    def __init__(
        self,
        config: dict[str, Any],
        combinations: list[dict[str, Any]],
        source_cache_dir: Path,
        *,
        static_market_score_spec: Any,
        preselection_plans: dict | None,
    ) -> None:
        self.config = config
        self.combinations = combinations
        self.source_cache_dir = source_cache_dir
        self.static_market_score_spec = static_market_score_spec
        self.max_markets = config.get("max_markets")
        self.tail_hours = config.get("tail_hours")
        self.node_frame_cache = FeatureFrameCache()
        self.source_frame_cache: dict[tuple, dict[str, pd.DataFrame]] = {}
        self.shared_payload = config.get("shared_feature_spec_template") or None
        self.shared_specs = None
        self.shared_payload_key = ""
        self.shared_required_feature_markets: list[str] | None = None
        self.shared_output_feature_markets: list[str] | None = None
        self.shared_required_columns: set[str] | None = None
        self._shared_variants: dict[tuple, dict[str, pd.DataFrame]] = {}
        self._keep = _needed_feature_names(config, combinations, static_market_score_spec, candidate_inputs=False)
        if self.shared_payload:
            self._prepare_shared(preselection_plans)

    @property
    def has_shared(self) -> bool:
        return self.shared_specs is not None

    def candidate_feature_payload(self, context: dict[str, Any]) -> Any:
        """Feature payload candidate() expects for this context.

        With shared features: feature_spec_template only (None if absent).
        Without: shared and candidate templates rendered together, as before.
        """
        template = self.config.get("feature_spec_template")
        if self.has_shared:
            return _render_value(template, context) if template is not None else None
        payload: list[dict[str, Any]] = []
        if self.config.get("shared_feature_spec_template") is not None:
            payload.extend(_render_value(self.config["shared_feature_spec_template"], context) or [])
        if template is not None:
            payload.extend(_render_value(template, context) or [])
        return payload

    def candidate_required_markets(self, candidate: RenderedCandidate, feature_payload: Any) -> list[str] | None:
        """Markets candidate() builds features for, without building them."""
        if not self.has_shared:
            return _resolve_required_feature_markets(
                load_feature_specs_from_payload(feature_payload), candidate.universe, candidate.market_score_spec)
        required = self.shared_required_feature_markets
        if feature_payload is not None:
            per_run = _resolve_required_feature_markets(
                load_feature_specs_from_payload(feature_payload), candidate.universe, candidate.market_score_spec)
            if per_run is not None:
                required = sorted(set(required or ()) | set(per_run))
        return required

    def feature_key(
        self, candidate: RenderedCandidate, feature_payload: Any, required_markets: list[str] | None,
    ) -> tuple:
        """Candidates with the same key have the same features. The second item is the payload itself."""
        output_markets = _resolve_output_feature_markets(candidate.universe)
        score_path = self.config.get("market_scores_spec_json")
        return (
            tuple(sorted(candidate.data_usage_starts.items())),
            _canonical_payload_key(feature_payload),
            tuple(required_markets) if required_markets is not None else (),
            tuple(output_markets) if output_markets is not None else (),
            _canonical_payload_key(candidate.market_scores) if candidate.market_scores is not None
            else (str(Path(str(score_path)).resolve()) if score_path else ""),
            _canonical_payload_key(candidate.weight_market_scores)
            if candidate.weight_market_scores is not None else "",
        )

    def _prepare_shared(self, preselection_plans: dict | None) -> None:
        config = self.config
        run_name_template = config["run_name_template"]
        self.shared_specs = load_feature_specs_from_payload(self.shared_payload)
        self.shared_payload_key = _canonical_payload_key(self.shared_payload)
        required_sets: list[set[str]] = []
        output_sets: list[set[str]] = []
        resolvable = True
        for combo in self.combinations:
            context = dict(combo)
            context["run_name"] = run_name_template.format(**context)
            universe_payload = _render_value(config["universe_spec_template"], context)
            if preselection_plans is not None:
                universe_payload = _preselected_universe_payload(
                    universe_payload, preselection_plans[_canonical_payload_key(combo)])
            rendered_market_score_payload = (
                _render_value(config["market_scores_spec_template"], context)
                if config.get("market_scores_spec_template") is not None
                else None
            )
            market_score_spec = (
                load_market_score_spec_from_payload(rendered_market_score_payload)
                if rendered_market_score_payload is not None
                else self.static_market_score_spec
            )
            required_markets = _resolve_required_feature_markets(self.shared_specs, universe_payload, market_score_spec)
            if required_markets is None:
                resolvable = False
                break
            required_sets.append(set(required_markets))
            output_markets = _resolve_output_feature_markets(universe_payload)
            if output_markets is not None:
                output_sets.append(set(output_markets))
        if resolvable and required_sets:
            self.shared_required_feature_markets = sorted(set().union(*required_sets))
        if output_sets:
            self.shared_output_feature_markets = sorted(set().union(*output_sets))
        required_columns, _ = required_source_columns_for_feature_specs(self.shared_specs, SUPPORTED_SOURCE_COLUMNS)
        self.shared_required_columns = set(required_columns or {"trade_price"})

    def shared_variant(self, data_usage_starts: dict) -> dict[str, pd.DataFrame]:
        """Shared outputs under one data-usage (funding start) policy."""
        key = tuple(sorted(data_usage_starts.items()))
        variant = self._shared_variants.get(key)
        if variant is None:
            # The graph reads the raw columns itself, so no second copy stays here.
            variant = build_feature_frames_from_cache(
                self.source_cache_dir,
                self.shared_specs,
                market_columns=self.shared_required_feature_markets,
                output_market_columns=self.shared_output_feature_markets,
                max_markets=None if self.shared_required_feature_markets is not None else self.max_markets,
                tail_rows=self.tail_hours,
                frame_cache=self.node_frame_cache,
                frame_cache_namespace=(
                    "grid_v2",
                    "shared",
                    self.shared_payload_key,
                    tuple(sorted(self.shared_required_columns or ())),
                    tuple(self.shared_required_feature_markets or ()),
                    tuple(self.shared_output_feature_markets or ()),
                    self.tail_hours,
                    key,
                ),
                data_usage_starts=data_usage_starts,
                keep=_needed_feature_names(
                    self.config, self.combinations, self.static_market_score_spec, candidate_inputs=True),
            )
            if self.static_market_score_spec is not None:
                variant[self.static_market_score_spec.output_column] = build_market_score_frame(
                    variant, self.static_market_score_spec)
            self._shared_variants[key] = variant
        return variant

    def _source_frames(self, columns: set[str], required_feature_markets, uses_market_source) -> dict:
        source_cache_key = (
            tuple(sorted(columns)),
            tuple(required_feature_markets) if required_feature_markets is not None else (),
            None if (uses_market_source or required_feature_markets is not None) else self.max_markets,
        )
        source_frames = self.source_frame_cache.get(source_cache_key)
        if source_frames is None:
            source_frames = read_wide_frames_from_cache(
                self.source_cache_dir,
                list(source_cache_key[0]),
                market_columns=required_feature_markets,
                max_markets=source_cache_key[2],
            )
            self.source_frame_cache[source_cache_key] = source_frames
        return source_frames

    def candidate(
        self, candidate: RenderedCandidate, feature_payload: Any,
    ) -> tuple[dict[str, pd.DataFrame], list[str] | None]:
        """(feature frames, required feature markets) for one candidate."""
        universe_payload = candidate.universe
        market_score_spec = candidate.market_score_spec
        weight_market_score_spec = candidate.weight_market_score_spec
        data_usage_starts = candidate.data_usage_starts
        output_feature_markets = _resolve_output_feature_markets(universe_payload)
        if self.has_shared:
            required_feature_markets = self.shared_required_feature_markets
            feature_frames = dict(self.shared_variant(data_usage_starts))
            if feature_payload is not None:
                feature_specs = load_feature_specs_from_payload(feature_payload)
                per_run_required = _resolve_required_feature_markets(feature_specs, universe_payload, market_score_spec)
                if per_run_required is not None:
                    required_feature_markets = sorted(set(required_feature_markets or ()) | set(per_run_required))
                required_columns, uses_market_source = required_source_columns_for_feature_specs(
                    feature_specs, SUPPORTED_SOURCE_COLUMNS)
                # Shared raw frames already have the candidate's history
                # policy. Re-reading the same columns only adds unused copies.
                needed_columns = {
                    name for name in (required_columns or {"trade_price"})
                    if name not in feature_frames or (
                        required_feature_markets is not None
                        and not set(required_feature_markets).issubset(feature_frames[name].columns))
                }
                source_frames = (
                    self._source_frames(needed_columns, required_feature_markets, uses_market_source)
                    if needed_columns else {}
                )
                per_run_source_frames = dict(source_frames)
                per_run_source_frames.update(feature_frames)
                per_run_source_frames = select_feature_input_frames(feature_specs, per_run_source_frames)
                per_run_frames = build_feature_frames_from_cache(
                    self.source_cache_dir,
                    feature_specs,
                    market_columns=required_feature_markets,
                    output_market_columns=output_feature_markets,
                    max_markets=None if required_feature_markets is not None else self.max_markets,
                    tail_rows=self.tail_hours,
                    source_frames=per_run_source_frames,
                    data_usage_starts=data_usage_starts,
                    frame_cache=self.node_frame_cache,
                    frame_cache_namespace=(
                        "grid_v2",
                        "per_run",
                        tuple(required_feature_markets or ()),
                        tuple(output_feature_markets or ()),
                        self.tail_hours,
                    ),
                    # A candidate feature replaces a shared frame of the same name.
                    keep=None if self._keep is None else self._keep | set(feature_frames),
                )
                for spec in feature_specs:
                    name = spec.resolved_column_name()
                    if name in per_run_frames:
                        feature_frames[name] = per_run_frames[name]
                if candidate.market_scores is not None:
                    feature_frames[market_score_spec.output_column] = build_market_score_frame(
                        feature_frames, market_score_spec)
            if weight_market_score_spec is not None:
                feature_frames[weight_market_score_spec.output_column] = build_market_score_frame(
                    feature_frames, weight_market_score_spec)
            return feature_frames, required_feature_markets

        feature_specs = load_feature_specs_from_payload(feature_payload)
        required_feature_markets = _resolve_required_feature_markets(feature_specs, universe_payload, market_score_spec)
        required_columns, uses_market_source = required_source_columns_for_feature_specs(
            feature_specs, SUPPORTED_SOURCE_COLUMNS)
        source_frames = self._source_frames(
            set(required_columns or {"trade_price"}), required_feature_markets, uses_market_source)
        feature_frames = build_feature_frames_from_cache(
            self.source_cache_dir,
            feature_specs,
            market_columns=required_feature_markets,
            output_market_columns=output_feature_markets,
            max_markets=None if required_feature_markets is not None else self.max_markets,
            tail_rows=self.tail_hours,
            source_frames=source_frames,
            data_usage_starts=data_usage_starts,
            frame_cache=self.node_frame_cache,
            frame_cache_namespace=(
                "grid_v2",
                "per_run",
                tuple(required_feature_markets or ()),
                tuple(output_feature_markets or ()),
                self.tail_hours,
            ),
            keep=self._keep,
        )
        if market_score_spec is not None:
            feature_frames = dict(feature_frames)
            feature_frames[market_score_spec.output_column] = build_market_score_frame(feature_frames, market_score_spec)
        if weight_market_score_spec is not None:
            feature_frames = dict(feature_frames)
            feature_frames[weight_market_score_spec.output_column] = build_market_score_frame(
                feature_frames, weight_market_score_spec)
        return feature_frames, required_feature_markets


def _resolve_prune_inactive_price_columns(
    vectorbt_payload: dict[str, Any],
    *,
    has_explicit_universe_markets: bool,
) -> bool:
    value = vectorbt_payload.get("prune_inactive_price_columns", "auto")
    if value is None:
        value = "auto"
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "auto":
            return not has_explicit_universe_markets
        if normalized in {"1", "true", "yes", "y"}:
            return True
        if normalized in {"0", "false", "no", "n"}:
            return False
        raise ValueError("prune_inactive_price_columns must be true, false, or 'auto'")
    return bool(value)


def _prune_inactive_target_columns(
    target: pd.DataFrame, *, keep_markets: set[str] | None = None,
) -> pd.DataFrame:
    """Drop only markets with no nonzero request anywhere in this evaluation.

    Keep earlier positions and their zero exits. NaN hold instructions remain
    unchanged for retained markets. Cash-only runs keep one original market,
    since the native futures engines require a nonempty execution universe.
    """
    keep = keep_markets or set()
    active = target.fillna(0.0).ne(0.0).any(axis=0)
    columns = [column for column in target.columns if active[column] or column in keep]
    if not columns and len(target.columns):
        columns = [target.columns[0]]
    return target.loc[:, columns]


def _resolve_required_feature_markets(
    feature_specs,
    universe_payload: dict[str, Any],
    market_score_spec=None,
) -> list[str] | None:
    universe_spec = load_universe_spec_from_payload(universe_payload)
    explicit_markets: set[str] = set()
    if universe_spec.allowed_markets:
        explicit_markets.update(str(market).upper() for market in universe_spec.allowed_markets)
    referenced_markets: set[str] = set()
    if market_score_spec is not None:
        referenced_markets.update(required_markets_for_market_score_spec(market_score_spec))
    referenced_markets.update(referenced_markets_for_feature_specs(feature_specs))
    if explicit_markets:
        return sorted(explicit_markets | referenced_markets)
    return None


def _resolve_output_feature_markets(universe_payload: dict[str, Any]) -> list[str] | None:
    universe_spec = load_universe_spec_from_payload(universe_payload)
    if not universe_spec.allowed_markets:
        return None
    return sorted(str(market).upper() for market in universe_spec.allowed_markets)


def _preselected_universe_payload(payload, plan):
    if plan is None or not plan["project"]:
        return payload
    payload = copy.deepcopy(payload)
    # spec_io merges file + inline lists, so the original file must not widen it.
    payload.pop("allowed_markets_file", None)
    payload["allowed_markets"] = plan["markets"]
    return payload


def _read_warning_frame(
    source_cache_dir: Path,
    *,
    market_columns: list[str] | None = None,
    max_markets: int | None = None,
    require_warning: bool = False,
) -> pd.DataFrame:
    warning_path = source_cache_dir / "market_warning.parquet"
    if not warning_path.exists():
        if require_warning:
            raise FileNotFoundError(f"market_warning.parquet is required when exclude_warnings=true: {warning_path}")
        return pd.DataFrame()

    requested_columns = None if market_columns is None else sorted({str(column).upper() for column in market_columns})
    try:
        warning_frame = pd.read_parquet(warning_path, columns=requested_columns)
    except Exception:
        warning_frame = pd.read_parquet(warning_path)
        if requested_columns is not None:
            warning_frame = warning_frame.reindex(columns=requested_columns)
    warning_frame.index = pd.to_datetime(warning_frame.index, utc=False)
    if requested_columns is not None:
        warning_frame = warning_frame.reindex(columns=requested_columns)
    elif max_markets is not None:
        warning_frame = warning_frame.reindex(columns=sorted(warning_frame.columns)[:max_markets])
    return warning_frame.sort_index().sort_index(axis=1)


class WarningFrameCache:
    """Exchange warning frames, read once per market set."""

    def __init__(self, source_cache_dir: Path, max_markets: int | None) -> None:
        self.source_cache_dir = source_cache_dir
        self.max_markets = max_markets
        self._frames: dict[tuple, pd.DataFrame] = {}

    def get(self, universe_payload: dict[str, Any], required_markets: list[str] | None) -> tuple[tuple, pd.DataFrame]:
        """(cache key, frame) for one candidate's universe."""
        max_markets = None if required_markets is not None else self.max_markets
        required = bool(load_universe_spec_from_payload(universe_payload).exclude_warnings)
        key = (tuple(required_markets) if required_markets is not None else (), max_markets, required)
        if key not in self._frames:
            self._frames[key] = _read_warning_frame(
                self.source_cache_dir, market_columns=required_markets, max_markets=max_markets,
                require_warning=required)
        return key, self._frames[key]


def _build_strategy_sleeve_parts(
    source_cache_dir: Path,
    feature_frames: dict[str, pd.DataFrame],
    warning_frame: pd.DataFrame,
    account_universe_payload: dict[str, Any],
    sleeves: tuple[dict, ...],
    vectorbt_payload: dict[str, Any],
    *,
    policy_index: pd.Index | None = None,
    holding_eval_start: pd.Timestamp | None = None,
    holding_eval_end: pd.Timestamp | None = None,
    trim_start_mode: str | None = None,
    part_cache: dict | None = None,
    cache_owner: tuple | None = None,
) -> tuple[list[dict[str, Any]], dict]:
    """Build each sleeve's full-history targets with the ordinary pipeline.

    A sleeve keeps only the markets it ever targets with a nonzero weight, so
    its zero rows for other markets cannot re-request another sleeve's holdings.
    Zero-capital sleeves are skipped. Walk-forward windows pass their
    observed-policy index and holding window, exactly as the single-strategy
    window path does.

    Memory: each part stores only its request rows. change_only sleeves store
    their full-history change_only rows; a window start state is rebuilt from
    them by _strategy_sleeve_request_frame. part_cache reuses a part when the
    same feature/warning objects, sleeve weight payload, policy-adjusted
    universe and holding window recur (walk-forward folds). cache_owner names
    the source objects that define validity when callers pass re-aligned copies.
    """
    reference_index = next(iter(feature_frames.values())).index
    markets = next(iter(feature_frames.values())).columns
    account_universe = load_universe_spec_from_payload(account_universe_payload)
    parts, exclusions = [], {}
    for sleeve in sleeves:
        if sleeve["capital"] == 0.0:
            continue
        payload = sleeve["universe_spec"] if sleeve["universe_spec"] is not None else account_universe_payload
        universe_spec = load_universe_spec_from_payload(payload)
        # Features, prices and warnings are loaded for the account universe.
        missing = sorted(set(universe_spec.allowed_markets or ()) - set(markets))
        if missing:
            raise ValueError(f"Strategy sleeve {sleeve['name']} markets are outside the account feature universe: {missing[:5]}")
        if universe_spec.exclude_warnings and not account_universe.exclude_warnings:
            raise ValueError(f"Strategy sleeve {sleeve['name']} exclude_warnings requires the account universe to load warnings")
        weight_spec = load_weight_spec_from_payload(sleeve["weight_spec"])
        validate_holding_selection_config(universe_spec, weight_spec, vectorbt_payload)
        universe_spec, sleeve_exclusions = apply_observed_universe_policy_v2(
            source_cache_dir, reference_index if policy_index is None else policy_index, markets, universe_spec,
            vectorbt_payload)
        exclusions.update(sleeve_exclusions)
        universe_frames, selection_start = feature_frames, None
        if universe_spec.holding is not None:
            selection_start = holding_selection_start(vectorbt_payload, eval_start=holding_eval_start,
                                                      trim_start_mode=trim_start_mode)
        owner = cache_owner if cache_owner is not None else (feature_frames, warning_frame)
        cache_key = (tuple(id(item) for item in owner), _canonical_payload_key(sleeve["weight_spec"]),
                     repr(universe_spec), tuple(sleeve.get("zero_markets") or ()), str(selection_start),
                     str(holding_eval_end) if universe_spec.holding is not None else None)
        cached = part_cache.get(cache_key) if part_cache is not None else None
        if cached is not None and len(cached[0]) == len(owner) and all(a is b for a, b in zip(cached[0], owner)):
            parts.append({**cached[2], "name": sleeve["name"], "capital": sleeve["capital"]})
            continue
        if universe_spec.holding is not None and holding_eval_end is not None:
            universe_frames = {name: frame.loc[frame.index < holding_eval_end]
                               for name, frame in feature_frames.items()}
        universe_result = build_universe_mask_v2(
            universe_frames, warning_frame, universe_spec, selection_start=selection_start)
        frame = build_weight_frame_v2(universe_result.selection_mask, weight_spec, feature_frames,
                                      base_eligible_mask=universe_result.base_eligible_mask)
        del universe_result
        if sleeve.get("zero_markets"):
            # The sleeve never owns them, so their share stays in cash and other sleeves keep theirs.
            frame = frame.drop(columns=sleeve["zero_markets"], errors="ignore")
        change_only = is_change_only_weight_output(weight_spec)
        if change_only:
            frame = frame.ffill().fillna(0.0)
        nonzero = frame.fillna(0.0).ne(0.0)
        owned = nonzero.any(axis=0)
        frame = frame.loc[:, owned[owned].index]
        # Ownership starts at the sleeve's first nonzero target for each market,
        # so later data cannot add requests on earlier rows.
        first_target = nonzero.loc[:, frame.columns].idxmax(axis=0)
        del nonzero
        if change_only:
            frame = to_change_only_target_frame(frame, scope=weight_spec.change_only_scope)
        part = {"frame": frame.loc[frame.notna().any(axis=1).to_numpy()].copy(), "index": reference_index,
                "first_target": first_target, "change_only": change_only,
                "change_only_scope": weight_spec.change_only_scope}
        del frame
        if part_cache is not None:
            part_cache[cache_key] = (owner, None, part)
        parts.append({**part, "name": sleeve["name"], "capital": sleeve["capital"]})
    if not parts or not any(len(part["frame"].columns) for part in parts):
        raise ValueError("strategy_sleeves produced no nonzero target in any sleeve")
    return parts, exclusions


def _strategy_sleeve_request_frame(parts: list[dict[str, Any]], start, end=None) -> pd.DataFrame:
    """Account requests on the reference rows in [start, end).

    Equivalent to slicing each sleeve's dense targets to the window, applying
    its own change_only conversion (first window row = full target state),
    dropping requests before the sleeve owns a market and merging. Parts hold
    only request rows, and the merge places them on the window directly.
    Parts are not modified.
    """
    index = parts[0]["index"]
    keep = (index >= start) if start is not None else np.zeros(len(index), dtype=bool)
    if end is not None:
        keep &= index < end
    window = index[keep]
    frames = []
    for part in parts:
        rows = part["frame"]
        if not len(window) or not len(rows.columns):
            # A sleeve that never targets a market (for example a change_only signal that
            # stays off over the whole history) has no requests and no state to restore.
            frames.append(rows.iloc[0:0])
            continue
        first = window[0]
        inside = rows.loc[(rows.index >= first) & (rows.index <= window[-1])]
        if part["change_only"]:
            # Full-history change_only rows begin with the first reference row,
            # so the latest value per market up to the window start is the dense state.
            state = rows.loc[rows.index <= first].ffill().iloc[-1].fillna(0.0)
            inside = pd.concat([state.to_frame(first).T.astype(float), inside.loc[inside.index > first]])
        owned_rows = inside.index.to_numpy()[:, None] >= part["first_target"].reindex(inside.columns).to_numpy()[None, :]
        frames.append(inside.where(owned_rows))
        del inside
    return combine_strategy_sleeve_frames(frames, [part["capital"] for part in parts], index=window)


def _validate_strategy_sleeve_run(vectorbt_payload: dict[str, Any], preselection: dict | None) -> None:
    if preselection is not None:
        raise ValueError("strategy_sleeves cannot be combined with preselection")
    if str(vectorbt_payload.get("engine", "vectorbt")).lower() != "numba_futures":
        # Per-cell NaN holds in the merged frame are verified only for this engine.
        raise ValueError("strategy_sleeves currently supports only engine='numba_futures'")


def _strategy_sleeve_metadata(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    owners: Counter[str] = Counter(str(column) for part in parts for column in part["frame"].columns)
    return [{"name": part["name"], "capital": part["capital"], "markets": len(part["frame"].columns),
             "change_only": part["change_only"],
             "shared_markets": sorted(str(c) for c in part["frame"].columns if owners[str(c)] > 1)}
            for part in parts]


def build_target_request_frame_v2(
    source_cache_dir: Path,
    feature_frames: dict[str, pd.DataFrame],
    warning_frame: pd.DataFrame,
    universe_payload: dict[str, Any],
    weight_payload: dict[str, Any],
    vectorbt_payload: dict[str, Any],
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Target requests _run_v2_backtest passes to the engine for one candidate.

    Same steps and order as _run_v2_backtest without its caches and price
    loading: strategy sleeve parts and merge, or universe -> weights ->
    change_only, column pruning and start trimming. Rows are execution-bar
    opening times; NaN keeps the quantity, 0 closes. Preselection is not
    supported. Live runners use this so their targets follow the backtest;
    tests compare it with the grid's engine input.
    """
    sleeves = load_strategy_sleeves_from_payload(weight_payload)
    reference_index = next(iter(feature_frames.values())).index
    warning_frame = warning_frame.reindex(index=reference_index)
    sleeve_parts = None
    weight_spec = None
    change_only_weights = False
    if sleeves is not None:
        _validate_strategy_sleeve_run(vectorbt_payload, None)
        sleeve_parts, data_exclusions = _build_strategy_sleeve_parts(
            source_cache_dir, feature_frames, warning_frame, universe_payload, sleeves, vectorbt_payload)
        active = np.zeros(len(reference_index), dtype=float)
        for part in sleeve_parts:
            rows = part["frame"]
            nonzero_rows = rows.index[rows.fillna(0.0).ne(0.0).any(axis=1).to_numpy()]
            active[reference_index.get_indexer(nonzero_rows)] = 1.0
        weight_frame = pd.DataFrame({"__sleeve_activity__": active}, index=reference_index)
    else:
        universe_spec = load_universe_spec_from_payload(universe_payload)
        weight_spec = load_weight_spec_from_payload(weight_payload)
        validate_holding_selection_config(universe_spec, weight_spec, vectorbt_payload)
        selection_start = holding_selection_start(vectorbt_payload) if universe_spec.holding is not None else None
        universe_spec, data_exclusions = apply_observed_universe_policy_v2(
            source_cache_dir, reference_index, next(iter(feature_frames.values())).columns, universe_spec, vectorbt_payload,
            required_markets=[weight_spec.hedge.market] if weight_spec.hedge is not None else ())
        universe_result = build_universe_mask_v2(
            feature_frames, warning_frame, universe_spec, selection_start=selection_start)
        weight_frame = build_weight_frame_v2(universe_result.selection_mask, weight_spec, feature_frames,
                                             base_eligible_mask=universe_result.base_eligible_mask)
        del universe_result
        change_only_weights = is_change_only_weight_output(weight_spec)
        if change_only_weights:
            weight_frame = weight_frame.ffill().fillna(0.0)
        if _resolve_prune_inactive_price_columns(
                vectorbt_payload, has_explicit_universe_markets=bool(universe_spec.allowed_markets)):
            keep_markets = {weight_spec.hedge.market} if weight_spec.hedge is not None else set()
            weight_frame = _prune_inactive_target_columns(weight_frame, keep_markets=keep_markets)
    trim_start_mode = str(vectorbt_payload.get("trim_start_mode", "none"))
    if trim_start_mode == "timestamp":
        trim_start_timestamp_value = vectorbt_payload.get("trim_start_timestamp")
        if trim_start_timestamp_value is None:
            raise ValueError("trim_start_mode='timestamp' requires vectorbt_spec.trim_start_timestamp")
        weight_frame = weight_frame.loc[weight_frame.index >= pd.Timestamp(str(trim_start_timestamp_value))]
    else:
        _, weight_frame, _ = trim_frames_to_first_weight(weight_frame, weight_frame, mode=trim_start_mode)
    if change_only_weights:
        weight_frame = to_change_only_target_frame(weight_frame, scope=weight_spec.change_only_scope)
    if sleeve_parts is not None:
        weight_frame = _strategy_sleeve_request_frame(
            sleeve_parts, weight_frame.index.min() if len(weight_frame.index) else None)
    info = {"data_exclusions": data_exclusions,
            "strategy_sleeves": _strategy_sleeve_metadata(sleeve_parts) if sleeve_parts is not None else None}
    return weight_frame, info


def build_candidate_target_requests(
    config: dict[str, Any],
    combo: dict[str, Any],
    source_cache_dir: Path,
    *,
    excluded_markets: Any = (),
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Target requests of one grid candidate (config + combo) from a source cache.

    Renders the candidate and prepares features and warnings the way the grid
    does, then returns build_target_request_frame_v2's result. source_cache_dir
    may be any cache in the same wide format (for example a live cache), so
    the config's own source_cache_dir is not read. Preselection is rejected.

    excluded_markets are added to the account universe and every sleeve
    universe after features are built, the way the observed-data policy adds
    its exclusions. A live cache uses it to repeat the research cache's
    whole-period data-policy exclusions, which a short REST history cannot see.
    """
    if config.get("preselection") is not None:
        raise ValueError("build_candidate_target_requests does not support preselection")
    static_market_score_spec = load_static_market_score_spec(config)
    candidate = render_candidate(
        config, combo, source_cache_dir, static_market_score_spec=static_market_score_spec)
    builder = CandidateFeatureBuilder(config, [dict(combo)], source_cache_dir,
                                      static_market_score_spec=static_market_score_spec,
                                      preselection_plans=None)
    feature_frames, required_feature_markets = builder.candidate(
        candidate, builder.candidate_feature_payload(candidate.context))
    universe_payload, weight_payload = candidate.universe, candidate.weight
    _, warning_frame = WarningFrameCache(source_cache_dir, config.get("max_markets")).get(
        universe_payload, required_feature_markets)
    extra = sorted({str(market).upper() for market in excluded_markets})
    if extra:
        def exclude(payload):
            return {**payload, "excluded_markets": sorted(set(payload.get("excluded_markets") or ()) | set(extra))}
        universe_payload = exclude(universe_payload)
        if load_strategy_sleeves_from_payload(weight_payload) is not None:
            weight_payload = {**weight_payload, "strategy_sleeves": [
                {**sleeve, "universe_spec": exclude(sleeve["universe_spec"])} if sleeve.get("universe_spec") is not None
                else sleeve for sleeve in weight_payload["strategy_sleeves"]]}
    frame, info = build_target_request_frame_v2(
        source_cache_dir, feature_frames, warning_frame, universe_payload, weight_payload, candidate.backtest)
    info.update(run_name=candidate.run_name, excluded_markets=extra, universe_payload=universe_payload,
                weight_payload=weight_payload, backtest_payload=candidate.backtest)
    return frame, info
