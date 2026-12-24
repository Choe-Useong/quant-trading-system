#!/usr/bin/env python3
from __future__ import annotations

import argparse
import copy
import csv
import json
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, replace
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib.candidate_targets_v2 import (
    CandidateFeatureBuilder,
    RenderedCandidate,
    WarningFrameCache,
    _build_strategy_sleeve_parts,
    _canonical_payload_key,
    _config_uses_strategy_sleeves,
    _grid_combinations,
    _passes_constraints,
    _read_warning_frame,
    _render_backtest_payload,
    _render_value,
    _resolve_required_feature_markets,
    _strategy_sleeve_metadata,
    _strategy_sleeve_request_frame,
    _validate_strategy_sleeve_run,
    load_static_market_score_spec,
    render_candidate,
)
from lib.dataframes import (
    CACHE_ELIGIBILITY_FRAME, build_long_frame_from_candle_dir, build_wide_frames_from_candle_dir,
)
from lib.feature_graph_v2 import (
    _spec_dependencies,
)
from lib.features_v2 import SUPPORTED_SOURCE_COLUMNS, build_feature_frames_from_cache
from lib.storage import limit_research_memory, replace_file
from lib.spec_io import (
    load_feature_specs_from_payload,
    load_strategy_sleeves_from_payload,
    load_universe_spec_from_payload,
    load_weight_spec_from_payload,
)
from lib.universe_v2 import (
    ENTRY_ELIGIBILITY_FRAME, build_universe_mask_v2, holding_selection_start, validate_holding_selection_config,
)
from lib.backtest_engine_v2 import (
    DEFAULT_ARTIFACT_FORMAT, BacktestResultV2, FuturesBankruptcyError,
    normalize_artifact_format, apply_observed_universe_policy_v2, funding_usage_starts_v2,
)
from lib.weights_v2 import (
    build_weight_frame_v2, is_change_only_weight_output, to_change_only_target_frame,
    _rebalance_mask,
)
from lib.backtest_run_v2 import (
    RunSettings, add_analysis_rows, load_run_prices, run_and_summarize, save_run_artifacts as write_run_artifacts,
)
from lib.performance_v2 import (
    print_summary,
    trim_frames_to_first_weight,
)


DEFAULT_CACHE_VALUE_COLUMNS = (
    "trade_price",
    "opening_price",
    "high_price",
    "low_price",
    "candle_acc_trade_volume",
    "candle_acc_trade_price",
    "timestamp",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run frame-native v2 cross-sectional grid from config JSON."
    )
    parser.add_argument("--config-json", required=True, help="Cross-sectional grid configuration JSON path")
    parser.add_argument("--research-exp-id", default=None,
                        help="Preregistered research DB experiment; after the run its cells are recorded")
    parser.add_argument("--research-db", default=None, help="Research DB path (default data/research_db/research.sqlite)")
    return parser


def _dynamic_universe_usage_key(
    *,
    feature_payload: Any,
    universe_payload: dict[str, Any],
    market_score_payload: Any,
    market_score_spec_path: object,
) -> str:
    return _canonical_payload_key(
        {
            "feature_payload": feature_payload,
            "universe_payload": _universe_payload_for_cache(universe_payload),
            "market_score_payload": market_score_payload,
            "market_score_spec_path": (
                str(Path(str(market_score_spec_path)).resolve())
                if market_score_spec_path
                else ""
            ),
        }
    )


def _dynamic_rank_usage_key(
    *,
    feature_payload: Any,
    market_score_payload: Any,
    market_score_spec_path: object,
) -> str:
    return _canonical_payload_key(
        {
            "feature_payload": feature_payload,
            "market_score_payload": market_score_payload,
            "market_score_spec_path": (
                str(Path(str(market_score_spec_path)).resolve())
                if market_score_spec_path
                else ""
            ),
        }
    )


def _drop_rank_cache_by_namespace(
    cache: dict[tuple[object, ...], pd.DataFrame],
    namespace: tuple[object, ...],
) -> int:
    keys = [
        key
        for key in cache
        if isinstance(key, tuple) and key[: len(namespace)] == namespace
    ]
    for key in keys:
        cache.pop(key, None)
    return len(keys)


def _universe_payload_for_cache(payload: dict[str, Any]) -> dict[str, Any]:
    cache_payload = copy.deepcopy(payload)
    cache_payload.pop("name", None)
    return cache_payload


def _universe_referenced_feature_names(payload: dict[str, Any]) -> set[str]:
    names: set[str] = set()

    def _add(value: Any) -> None:
        if value is not None and str(value):
            names.add(str(value))

    _add(payload.get("feature_column"))
    _add(payload.get("sort_column"))
    if payload.get("holding") is not None:
        _add(payload["holding"].get("exit_feature"))
    if payload.get("min_age_days") is not None:
        _add("trade_price")
    for item in payload.get("value_filters", []) or []:
        _add(item.get("feature_column"))
    for item in payload.get("rank_filters", []) or []:
        _add(item.get("feature_column"))
    for stage in payload.get("filter_stages", []) or []:
        for item in stage.get("filters", []) or []:
            _add(item.get("feature_column"))
    return names


def _feature_identity_map_from_payloads(payloads: list[Any]) -> dict[str, str]:
    identities: dict[str, str] = {}
    for payload in payloads:
        if not payload:
            continue
        specs = load_feature_specs_from_payload(payload)
        for item, spec in zip(payload, specs):
            identities[spec.resolved_column_name()] = _canonical_payload_key(item)
    return identities


class LazyCandidateFeatures(Mapping):
    """Read-only feature mapping built on first access and released after use.

    PBO and SPA evaluate candidates one at a time; holding every candidate's
    frames at once is what exhausted memory. Candidates with identical
    feature inputs share one instance (add_user); the frames are freed when
    the last of them calls release(), and a later pass rebuilds them.
    """

    def __init__(self, build) -> None:
        self._build = build
        self._frames: dict[str, pd.DataFrame] | None = None
        self._users = 0
        self._remaining = 0

    def add_user(self) -> "LazyCandidateFeatures":
        self._users += 1
        self._remaining += 1
        return self

    def load(self) -> dict[str, pd.DataFrame]:
        if self._frames is None:
            self._frames = self._build()
        return self._frames

    def release(self) -> None:
        self._remaining -= 1
        if self._remaining <= 0:
            self._frames = None
            self._remaining = self._users

    def __getitem__(self, key):
        return self.load()[key]

    def __iter__(self):
        return iter(self.load())

    def __len__(self) -> int:
        return len(self.load())


def materialize_candidate_features(value) -> dict[str, pd.DataFrame]:
    return value.load() if isinstance(value, LazyCandidateFeatures) else value


def release_candidate_features(value) -> None:
    if isinstance(value, LazyCandidateFeatures):
        value.release()


def _reference_index_key(index: pd.Index) -> tuple[int, str, str]:
    if len(index) == 0:
        return (0, "", "")
    return (len(index), str(index[0]), str(index[-1]))


def _universe_cache_key(
    universe_payload: dict[str, Any],
    feature_identities: dict[str, str],
    warning_cache_key: tuple[Any, ...],
    reference_index: pd.Index,
    backtest_payload: dict[str, Any] | None = None,
) -> tuple[Any, ...]:
    referenced_names = sorted(_universe_referenced_feature_names(universe_payload))
    referenced_feature_key = tuple(
        (name, feature_identities.get(name, "<missing>"))
        for name in referenced_names
    )
    # Feature specs can depend on other generated features. A universe may only
    # reference the final score column, while that score depends on a per-run
    # mask such as mcap_topn_mask. Include all feature identities so dependency
    # changes cannot accidentally reuse a stale universe result.
    all_feature_key = tuple(sorted(feature_identities.items()))
    key = (
        _canonical_payload_key(_universe_payload_for_cache(universe_payload)),
        referenced_feature_key,
        all_feature_key,
        warning_cache_key,
        _reference_index_key(reference_index),
    )
    if universe_payload.get("holding") is not None:
        key += (("holding_start", str(holding_selection_start(backtest_payload or {}))),)
    return key


def _selection_stats(weight_frame: pd.DataFrame) -> dict[str, float | int]:
    rebalance_mask = weight_frame.notna().any(axis=1)
    if not bool(rebalance_mask.any()):
        return {
            "rebalance_dates": 0,
            "active_rebalance_dates": 0,
            "avg_selected_count": 0.0,
            "min_selected_count": 0,
            "max_selected_count": 0,
            "avg_selected_count_active": 0.0,
            "min_selected_count_active": 0,
            "max_selected_count_active": 0,
            "weight_rows": 0,
        }
    # Asset-scope requests leave unchanged holdings as NaN. Count the resolved
    # target book, rather than just markets requesting an order on this row.
    counts = weight_frame.loc[rebalance_mask].ffill().fillna(0.0).ne(0.0).sum(axis=1)
    values = [int(value) for value in counts.tolist()]
    active_values = [value for value in values if value > 0]
    return {
        "rebalance_dates": len(values),
        "active_rebalance_dates": len(active_values),
        "avg_selected_count": (sum(values) / len(values)) if values else 0.0,
        "min_selected_count": min(values) if values else 0,
        "max_selected_count": max(values) if values else 0,
        "avg_selected_count_active": (sum(active_values) / len(active_values)) if active_values else 0.0,
        "min_selected_count_active": min(active_values) if active_values else 0,
        "max_selected_count_active": max(active_values) if active_values else 0,
        "weight_rows": int(sum(values)),
    }


def _attach_plateau_air_mean(
    result_frame: pd.DataFrame,
    grid_config: dict[str, list[Any]],
) -> pd.DataFrame:
    if result_frame.empty:
        return result_frame
    if "Annualized Information Ratio" not in result_frame.columns:
        return result_frame

    grid_axes = [key for key in grid_config.keys() if key in result_frame.columns]
    if not grid_axes:
        return result_frame

    numeric_axes: list[str] = []
    categorical_axes: list[str] = []
    axis_index: dict[str, dict[Any, int]] = {}
    for axis in grid_axes:
        values = list(grid_config.get(axis, []))
        if not values:
            continue
        if all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
            numeric_axes.append(axis)
            axis_index[axis] = {value: idx for idx, value in enumerate(values)}
        else:
            categorical_axes.append(axis)

    if not numeric_axes:
        return result_frame

    frame = result_frame.copy()
    frame["Plateau AIR Mean"] = float("nan")

    def _group_key(value: Any) -> Any:
        if isinstance(value, (list, dict, set)):
            return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        return value

    group_cols = ["status"] if "status" in frame.columns else []
    temporary_group_cols: list[str] = []
    for axis in categorical_axes:
        group_col = f"__plateau_group_{axis}"
        frame[group_col] = frame[axis].map(_group_key)
        temporary_group_cols.append(group_col)
    group_cols.extend(temporary_group_cols)
    grouped = frame.groupby(group_cols, dropna=False) if group_cols else [(None, frame)]

    for _, group in grouped:
        ok_group = group[group["status"] == "ok"].copy() if "status" in group.columns else group.copy()
        if ok_group.empty:
            continue
        indexed_positions = {
            axis: ok_group[axis].map(axis_index[axis])
            for axis in numeric_axes
        }
        for idx, row in ok_group.iterrows():
            keep = ok_group.index != idx
            for axis in numeric_axes:
                row_pos = axis_index[axis].get(row[axis])
                if row_pos is None:
                    keep &= False
                    continue
                keep &= indexed_positions[axis].sub(row_pos).abs().le(1)
            neighbors = ok_group[keep]
            if neighbors.empty:
                continue
            frame.loc[idx, "Plateau AIR Mean"] = pd.to_numeric(
                neighbors["Annualized Information Ratio"],
                errors="coerce",
            ).mean()
    return frame.drop(columns=temporary_group_cols, errors="ignore")


def _preselection_specs(feature_specs, universe_payload):
    """Resolve only the declared ancestors of the preselection conditions."""
    by_name = {}
    for spec in feature_specs:
        name = spec.resolved_column_name()
        if name in by_name and by_name[name] != spec:
            raise ValueError(f"Conflicting preselection feature definitions: {name}")
        by_name[name] = spec
    needed = set()
    visiting = set()

    def visit(name):
        if name not in by_name or name in needed:
            return  # Raw/custom inputs are resolved by the existing graph.
        if name in visiting:
            raise ValueError(f"Cyclic preselection feature dependency: {name}")
        visiting.add(name)
        for dependency in _spec_dependencies(by_name[name], SUPPORTED_SOURCE_COLUMNS):
            visit(dependency)
        visiting.remove(name)
        needed.add(name)

    roots = _universe_referenced_feature_names(universe_payload)
    for name in roots:
        visit(name)
    raw_roots = [{"source": name} for name in sorted(roots)
                 if name in SUPPORTED_SOURCE_COLUMNS and name not in by_name]
    return load_feature_specs_from_payload(raw_roots) + [spec for name, spec in by_name.items() if name in needed]


def _preselection_changes_cross_section(feature_specs):
    """Future-dependent column unions cannot change a cross-sectional feature."""
    kinds = {"cross_rank", "cross_percentile", "group_demean", "group_rank",
             "group_percentile", "corr_greedy_filter"}
    return any(spec.breadth is not None or any(step.kind in kinds for step in spec.steps)
               for spec in feature_specs)


def _preselection_source_identity(source_cache_dir):
    # Metadata identifies ordinary cache generations without scanning gigabytes
    # of prices on each full-grid run. Adaptive search also hashes actual inputs.
    paths = sorted(p for p in source_cache_dir.iterdir() if p.suffix in {".parquet", ".json"})
    return {p.name: [p.stat().st_size, p.stat().st_mtime_ns, p.stat().st_ctime_ns] for p in paths}


def _prepare_grid_preselection(config, source_cache_dir, out_dir, combinations):
    """Optional grid orchestration; no changes to feature/weight/engine semantics."""
    if config.get("preselection") is None:
        return None
    block = config["preselection"]
    if not isinstance(block, dict) or set(block) - {"rebalance_frequency", "universe_spec"}:
        raise ValueError("preselection must contain universe_spec and optional rebalance_frequency")
    if not isinstance(block.get("universe_spec"), dict):
        raise ValueError("preselection.universe_spec must be an object")
    source_identity = _preselection_source_identity(source_cache_dir)
    runtime = {name: version(name) for name in ("pandas", "numpy", "numba", "scikit-learn", "hmmlearn")}
    runtime["python"] = sys.version
    implementation = {
        name: sha256((ROOT_DIR / name).read_bytes()).hexdigest()
        for name in ("scripts/run_cross_section_grid_v2.py", "lib/candidate_targets_v2.py", "lib/feature_graph_v2.py",
                     "lib/features_v2.py", "lib/universe_v2.py", "lib/weights_v2.py",
                     "lib/dataframes.py", "lib/spec_io.py", "lib/specs.py", "lib/backtest_engine_v2.py",
                     "lib/funding_schedule_v2.py")
    }
    plans, reused = {}, {}
    directory = out_dir / "preselection"
    directory.mkdir(parents=True, exist_ok=True)
    for combo in combinations:
        context = {**combo, "run_name": config["run_name_template"].format(**combo)}
        settings = _render_value(block, context)
        frequency = str(settings.get("rebalance_frequency", "daily")).strip().lower()
        _rebalance_mask(pd.date_range("2024-01-01", periods=1), frequency)  # Validate early.
        universe_payload = _render_value(config["universe_spec_template"], context)
        original = load_universe_spec_from_payload(universe_payload)
        selection_payload = settings["universe_spec"]
        spec = load_universe_spec_from_payload(selection_payload)
        if spec.holding is not None:
            raise ValueError("preselection is an entry screen and cannot contain universe.holding")
        lags = [spec.lag, spec.signal_lag, *(f.lag for f in spec.value_filters),
                *(f.lag for f in spec.rank_filters), *(f.lag for s in spec.filter_stages for f in s.filters)]
        if any(type(lag) is not int or lag < 0 for lag in lags):
            raise ValueError("preselection lags must be non-negative integers")
        if spec.mode not in {"all", "top_n", "quantile"} or (spec.mode == "top_n" and spec.top_n <= 0):
            raise ValueError("Invalid preselection universe mode/top_n")
        allowed = set(original.allowed_markets)
        if spec.allowed_markets:
            allowed = allowed.intersection(spec.allowed_markets) if allowed else set(spec.allowed_markets)
            if not allowed:
                raise ValueError("preselection and strategy allowed_markets have no intersection")
        spec = replace(spec, allowed_markets=tuple(sorted(allowed)),
                       excluded_markets=tuple(sorted(set(original.excluded_markets) | set(spec.excluded_markets))),
                       exclude_warnings=original.exclude_warnings or spec.exclude_warnings,
                       min_age_days=max(original.min_age_days or 0, spec.min_age_days or 0) or None)
        all_specs = load_feature_specs_from_payload(config.get("shared_feature_spec_template") or [])
        all_specs += load_feature_specs_from_payload(_render_value(config.get("feature_spec_template") or [], context))
        selection_specs = _preselection_specs(all_specs, selection_payload)
        # A wider context is intentional for these features. Keep it intact and
        # still apply the date-specific screen; never silently change ranks.
        backend = _render_backtest_payload(config, context)
        projection_reason = None
        if _preselection_changes_cross_section(all_specs):
            projection_reason = "cross_sectional_features"
        elif (config.get("tail_hours") or 0) > 0:
            projection_reason = "per_market_tail_timeline"
        elif backend.get("benchmark_mode") in {"portfolio_group", "portfolio_group_rebalance"}:
            projection_reason = "portfolio_benchmark_universe"
        project = projection_reason is None
        identity = dict(version=1, source=str(source_cache_dir.resolve()), files=source_identity,
                        implementation=implementation, runtime=runtime, universe=asdict(spec), frequency=frequency,
                        features=[asdict(s) for s in selection_specs], backend=backend,
                        max_markets=config.get("max_markets"), tail_hours=config.get("tail_hours"))
        identity = json.loads(_canonical_payload_key(identity))
        key = sha256(_canonical_payload_key(identity).encode("utf-8")).hexdigest()
        if key not in reused:
            manifest_path, mask_path = directory / (key + ".json"), directory / (key + ".parquet")
            sampled, audit = None, None
            if manifest_path.exists() and mask_path.exists():
                try:
                    audit = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if audit["identity"] == identity and audit["mask_sha256"] == sha256(mask_path.read_bytes()).hexdigest():
                        sampled = pd.read_parquet(mask_path)
                        if (not isinstance(sampled.index, pd.DatetimeIndex)
                                or not sampled.index.is_unique or not sampled.index.is_monotonic_increasing
                                or not sampled.columns.is_unique or sampled.isna().any().any()
                                or not all(dtype == bool for dtype in sampled.dtypes)
                                or audit["selected_markets"] != sampled.columns[sampled.any(axis=0)].tolist()
                                or audit["candidate_markets"] != len(sampled.columns)
                                or audit["sampled_rows"] != len(sampled)):
                            sampled = None
                except (OSError, ValueError, KeyError):
                    sampled = None
            cached = sampled is not None
            if sampled is None:
                required_markets = _resolve_required_feature_markets(selection_specs, asdict(spec))
                # Age needs the actual trade history, even if screening only volume.
                build_specs = selection_specs
                if spec.min_age_days is not None and not any(s.resolved_column_name() == "trade_price" for s in build_specs):
                    build_specs = load_feature_specs_from_payload([{"source": "trade_price"}]) + build_specs
                frames = build_feature_frames_from_cache(
                    source_cache_dir, build_specs, market_columns=required_markets,
                    output_market_columns=sorted(allowed) if allowed else None,
                    max_markets=None if required_markets is not None else config.get("max_markets"),
                    tail_rows=config.get("tail_hours"),
                    data_usage_starts=funding_usage_starts_v2(source_cache_dir, backend))
                index = next(iter(frames.values())).index
                spec_with_policy, exclusions = apply_observed_universe_policy_v2(
                    source_cache_dir, index, next(iter(frames.values())).columns, spec, backend)
                warnings = _read_warning_frame(source_cache_dir, market_columns=required_markets,
                    max_markets=None if required_markets is not None else config.get("max_markets"),
                    require_warning=spec.exclude_warnings)
                result = build_universe_mask_v2(frames, warnings.reindex(index=index), spec_with_policy)
                sampled = result.selection_mask.loc[_rebalance_mask(index, frequency)].copy()
                # Raw inputs / all hourly Boolean workspaces are no longer needed.
                del frames, warnings, result
                selected = sampled.columns[sampled.any(axis=0)].tolist()
                audit = dict(identity=identity, selected_markets=selected,
                             candidate_markets=len(sampled.columns), sampled_rows=len(sampled),
                             data_exclusions=exclusions)
                temporary = mask_path.with_suffix(".parquet.tmp")
                sampled.to_parquet(temporary)
                replace_file(temporary, mask_path)
                audit["mask_sha256"] = sha256(mask_path.read_bytes()).hexdigest()
                temporary = manifest_path.with_suffix(".json.tmp")
                temporary.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
                replace_file(temporary, manifest_path)
            reused[key] = dict(key=key, mask=sampled, audit=audit,
                               manifest_path=str(manifest_path.resolve()), mask_path=str(mask_path.resolve()))
            print(f"[preselection] {'reused' if cached else 'built'} {len(audit['selected_markets'])}"
                  f"/{audit['candidate_markets']} markets; {audit['sampled_rows']} selection dates")
        plan = dict(reused[key], project=project, projection_reason=projection_reason)
        projected = set(plan["audit"]["selected_markets"])
        weight = load_weight_spec_from_payload(_render_value(config["weight_spec_template"], context))
        if weight.hedge is not None:
            projected.add(weight.hedge.market)
        if weight.defensive_sleeve is not None:
            projected.update(weight.defensive_sleeve.markets)
        # A cash-only run still needs one price column for the existing engines.
        if not projected and len(plan["mask"].columns):
            projected.add(plan["mask"].columns[0])
        if not projected:
            raise ValueError("No source markets available for preselection")
        plan["markets"] = sorted(projected)
        plans[_canonical_payload_key(combo)] = plan
    if any(not p["project"] for p in plans.values()):
        reasons = sorted({p["projection_reason"] for p in plans.values() if not p["project"]})
        print(f"[preselection] retain full input universe ({', '.join(reasons)}); date filters still apply")
    return plans


def _preselection_universe_frames(feature_frames, universe_spec, preselection):
    """Apply the dated screen only to selection; preserve allocation history."""
    if preselection is None:
        return feature_frames
    reference_index = next(iter(feature_frames.values())).index
    columns = feature_frames[universe_spec.sort_column or universe_spec.feature_column].columns
    sampled = preselection["mask"].reindex(columns=columns, fill_value=False)
    selected = sampled.reindex(index=reference_index, method="ffill").fillna(False).astype(bool)
    usage = feature_frames.get(CACHE_ELIGIBILITY_FRAME)
    if usage is not None:
        selected &= usage.reindex(index=reference_index, columns=columns).eq(True)
    # Do not propagate the temporary selection boundary to the weight wrapper's
    # forced-zero logic or to rolling/state feature history.
    universe_frames = dict(feature_frames)
    if universe_spec.holding is not None:
        universe_frames[ENTRY_ELIGIBILITY_FRAME] = selected
    else:
        universe_frames[CACHE_ELIGIBILITY_FRAME] = selected
    return universe_frames


def _write_numeric_cache(
    candle_dir: Path,
    cache_dir: Path,
    max_markets: int | None,
    tail_rows: int | None,
) -> None:
    frames, meta_by_market = build_wide_frames_from_candle_dir(
        candle_dir,
        DEFAULT_CACHE_VALUE_COLUMNS,
        max_markets=max_markets,
        tail_rows=tail_rows,
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    for column, frame in frames.items():
        frame.to_parquet(cache_dir / f"{column}.parquet")
    meta_frame = (
        pd.DataFrame.from_records(sorted(meta_by_market.values(), key=lambda item: item["market"]))
        if meta_by_market
        else pd.DataFrame(columns=["market", "korean_name", "english_name", "market_warning"])
    )
    meta_frame.to_parquet(cache_dir / "market_meta.parquet", index=False)


def _write_warning_cache(
    candle_dir: Path,
    cache_dir: Path,
    max_markets: int | None,
    tail_rows: int | None,
) -> None:
    long_frame = build_long_frame_from_candle_dir(
        candle_dir,
        usecols=["date_utc", "market", "market_warning"],
        max_markets=max_markets,
        tail_rows=tail_rows,
    )
    if long_frame.empty:
        warning_frame = pd.DataFrame()
    else:
        warning_frame = (
            long_frame.assign(
                date_utc=pd.to_datetime(long_frame["date_utc"], utc=False),
                market=long_frame["market"].astype(str).str.upper(),
                market_warning=long_frame["market_warning"].astype(str).str.upper(),
            )
            .pivot(index="date_utc", columns="market", values="market_warning")
            .sort_index()
            .sort_index(axis=1)
        )
    warning_frame.to_parquet(cache_dir / "market_warning.parquet")


def _resolve_source_cache_dir(
    config: dict[str, Any],
    candle_dir: Path,
    out_dir: Path,
) -> Path:
    configured = config.get("source_cache_dir")
    if configured:
        return Path(str(configured))

    parts = candle_dir.as_posix().split("/")
    if len(parts) >= 4 and parts[0] == "data":
        timeframe = parts[-1]
        if parts[1] == "upbit_research" and parts[2] == "minutes":
            candidate = ROOT_DIR / "data" / "upbit_research_cache" / timeframe
            if candidate.exists():
                return candidate
        if parts[1] == "upbit" and parts[2] == "minutes":
            candidate = ROOT_DIR / "data" / "upbit_cache" / timeframe
            if candidate.exists():
                return candidate

    cache_dir = out_dir / "_source_cache"
    if not cache_dir.exists():
        _write_numeric_cache(
            candle_dir,
            cache_dir,
            max_markets=config.get("max_markets"),
            tail_rows=config.get("tail_hours"),
        )
        _write_warning_cache(
            candle_dir,
            cache_dir,
            max_markets=config.get("max_markets"),
            tail_rows=config.get("tail_hours"),
        )
    return cache_dir


def _run_v2_backtest(
    candle_dir: Path,
    source_cache_dir: Path,
    feature_frames: dict[str, pd.DataFrame],
    warning_frame: pd.DataFrame,
    required_feature_markets: list[str] | None,
    universe_payload: dict[str, Any],
    weight_payload: dict[str, Any],
    vectorbt_payload: dict[str, Any],
    backtest_dir: Path,
    price_frame_cache: dict[tuple[str, str, str, tuple[str, ...], int | None], pd.DataFrame],
    max_markets: int | None,
    tail_hours: int | None,
    compute_rolling_ir_enabled: bool,
    print_run_summary: bool,
    save_run_artifacts: bool,
    universe_cache: dict[tuple[Any, ...], Any] | None = None,
    universe_cache_key: tuple[Any, ...] | None = None,
    universe_rank_cache: dict[tuple[object, ...], pd.DataFrame] | None = None,
    universe_rank_cache_namespace: tuple[object, ...] | None = None,
    artifact_format: str = DEFAULT_ARTIFACT_FORMAT,
    prepared_cache: dict[str, Any] | None = None,
    preselection: dict | None = None,
) -> tuple[pd.Series, pd.DataFrame]:
    artifact_format = normalize_artifact_format(artifact_format)
    sleeves = load_strategy_sleeves_from_payload(weight_payload)
    reference_index = next(iter(feature_frames.values())).index
    warning_frame = warning_frame.reindex(index=reference_index)
    sleeve_parts = None
    if sleeves is not None:
        _validate_strategy_sleeve_run(vectorbt_payload, preselection)
        universe_spec = load_universe_spec_from_payload(universe_payload)
        weight_spec = None
        sleeve_parts, data_exclusions = _build_strategy_sleeve_parts(
            source_cache_dir, feature_frames, warning_frame, universe_payload, sleeves, vectorbt_payload)
        change_only_weights = False
        sleeve_markets = list(dict.fromkeys(column for part in sleeve_parts for column in part["frame"].columns))
        # One-column activity probe for trimming (first nonzero request of any
        # sleeve); the request frame itself is built after trimming.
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
        if data_exclusions and universe_cache_key is not None:
            universe_cache_key = (*universe_cache_key, ("observed_price_exclusions", tuple(sorted(data_exclusions))))

        universe_result = (
            universe_cache.get(universe_cache_key)
            if universe_cache is not None and universe_cache_key is not None
            else None
        )
        if universe_result is None:
            universe_frames = _preselection_universe_frames(feature_frames, universe_spec, preselection)
            universe_result = build_universe_mask_v2(
                universe_frames,
                warning_frame,
                universe_spec,
                rank_cache=universe_rank_cache,
                rank_cache_namespace=universe_rank_cache_namespace,
                selection_start=selection_start,
            )
            if universe_cache is not None and universe_cache_key is not None:
                universe_cache[universe_cache_key] = universe_result
        weight_frame = build_weight_frame_v2(universe_result.selection_mask, weight_spec, feature_frames,
                                           base_eligible_mask=universe_result.base_eligible_mask)
        change_only_weights = is_change_only_weight_output(weight_spec)
        if change_only_weights:
            weight_frame = weight_frame.ffill().fillna(0.0)

    settings = RunSettings.from_payload(vectorbt_payload, candle_dir, source_cache_dir)
    weight_frame, price_frame, benchmark_price_frame = load_run_prices(
        settings, vectorbt_payload, weight_frame, universe_spec=universe_spec, weight_spec=weight_spec,
        sleeve_markets=None if sleeve_parts is None else sleeve_markets,
        price_frame_cache=price_frame_cache, max_markets=max_markets)
    trim_start_mode = str(vectorbt_payload.get("trim_start_mode", "none"))
    trim_start_timestamp_value = vectorbt_payload.get("trim_start_timestamp")
    if trim_start_mode == "timestamp":
        if trim_start_timestamp_value is None:
            raise ValueError("trim_start_mode='timestamp' requires vectorbt_spec.trim_start_timestamp")
        trimmed_start_timestamp = pd.Timestamp(str(trim_start_timestamp_value))
        price_frame = price_frame.loc[price_frame.index >= trimmed_start_timestamp]
        weight_frame = weight_frame.loc[weight_frame.index >= trimmed_start_timestamp]
    else:
        # For sleeves the union probe holds every sleeve's raw targets, so the
        # first active row is the earliest first request of any sleeve.
        price_frame, weight_frame, trimmed_start_timestamp = trim_frames_to_first_weight(
            price_frame,
            weight_frame,
            mode=trim_start_mode,
        )
    if change_only_weights:
        weight_frame = to_change_only_target_frame(weight_frame, scope=weight_spec.change_only_scope)
    if sleeve_parts is not None:
        # Every sleeve trims to the same first row before its own change_only conversion.
        weight_frame = _strategy_sleeve_request_frame(
            sleeve_parts, weight_frame.index.min() if len(weight_frame.index) else None)
    sleeve_metadata = None if sleeve_parts is None else _strategy_sleeve_metadata(sleeve_parts)
    sleeve_parts = part = rows = None  # The engine needs only the merged frame; the parts can hold a gigabyte.

    run = run_and_summarize(
        settings, vectorbt_payload, price_frame, weight_frame, benchmark_price_frame,
        feature_frames=feature_frames, data_exclusions=data_exclusions,
        trim_start_mode=trim_start_mode, trimmed_start_timestamp=trimmed_start_timestamp,
        rolling_ir=compute_rolling_ir_enabled,
        strategy_sleeves=sleeve_metadata,
        prepared_cache=prepared_cache,
    )
    add_analysis_rows(run, backtest_dir, settings.init_cash, artifact_format)
    summary, portfolio = run.summary, run.portfolio
    if preselection is not None:
        summary.loc["Preselection Key"] = preselection["key"]
        summary.loc["Preselection Manifest"] = preselection["manifest_path"]
        if isinstance(portfolio, BacktestResultV2) and portfolio.metadata is not None:
            portfolio.metadata["preselection"] = {name: preselection[name]
                for name in ("key", "manifest_path", "mask_path", "project")}
    if print_run_summary:
        print_summary(summary)
    if save_run_artifacts:
        write_run_artifacts(run, backtest_dir, artifact_format, rolling_ir=compute_rolling_ir_enabled)
    return summary, weight_frame


class _GridCaches:
    """Work shared between candidates, dropped once no later candidate can use it.

    An exhaustive grid knows every candidate, so each entry lives until its last
    user is done. An adaptive search does not, so it keeps the current one only.
    """

    def __init__(self, config, combinations, *, adaptive: bool) -> None:
        self.adaptive = adaptive
        self.score_path = config.get("market_scores_spec_json")
        self.features: dict[tuple, dict[str, pd.DataFrame]] = {}
        self.prices: dict[tuple, pd.DataFrame] = {}
        self.universes: dict[tuple, Any] = {}
        self.universe_ranks: dict[tuple, pd.DataFrame] = {}
        # The numba preparation cache keeps one full set of execution arrays for the
        # next candidate. strategy_sleeves candidates request different market
        # unions, so it rarely hits and only overlaps the next candidate's peak.
        self.prepared: dict[str, Any] | None = None if _config_uses_strategy_sleeves(config, combinations) else {}
        self._uses: Counter[tuple[str, str]] = Counter()
        self._universe_keys: dict[str, set[tuple]] = {}
        self._rank_namespaces: dict[str, set[tuple]] = {}
        for combo in () if adaptive else combinations:
            context = {**combo, "run_name": config["run_name_template"].format(**combo)}

            def render(name, context=context):
                return _render_value(config[name], context) if config.get(name) is not None else None

            self._uses.update(self._usage(
                render("feature_spec_template"), render("universe_spec_template"),
                render("market_scores_spec_template")).items())

    def _usage(self, feature_payload, universe_payload, market_score_payload) -> dict[str, str]:
        usage = {
            "universe": _dynamic_universe_usage_key(
                feature_payload=feature_payload, universe_payload=universe_payload,
                market_score_payload=market_score_payload, market_score_spec_path=self.score_path),
            "rank": _dynamic_rank_usage_key(
                feature_payload=feature_payload, market_score_payload=market_score_payload,
                market_score_spec_path=self.score_path),
        }
        if feature_payload is not None:
            usage["features"] = _canonical_payload_key(feature_payload)
        return usage

    def usage(self, candidate: RenderedCandidate, feature_payload) -> dict[str, str]:
        return self._usage(feature_payload, candidate.universe, candidate.market_scores)

    def register(self, usage: dict[str, str], universe_key: tuple, rank_namespace: tuple) -> None:
        self._universe_keys.setdefault(usage["universe"], set()).add(universe_key)
        self._rank_namespaces.setdefault(usage["rank"], set()).add(rank_namespace)

    def release(self, usage: dict[str, str]) -> None:
        for item in usage.items():
            self._uses[item] -= 1
            if not self.adaptive and self._uses[item] > 0:
                continue
            del self._uses[item]
            kind, key = item
            if kind == "features":
                # Transform reuse is independent of the full candidate payload
                # and bounded by the builder's own LRU budget.
                for feature_key in [name for name in self.features if name[1] == key]:
                    del self.features[feature_key]
            elif kind == "universe":
                for universe_key in self._universe_keys.pop(key, ()):
                    self.universes.pop(universe_key, None)
            else:
                for namespace in self._rank_namespaces.pop(key, ()):
                    _drop_rank_cache_by_namespace(self.universe_ranks, namespace)


def _write_candidate_specs(specs_dir: Path, candidate: RenderedCandidate, feature_payload) -> None:
    specs = {"backtest": candidate.backtest, "universe": candidate.universe, "weights": candidate.weight}
    if feature_payload is not None:
        specs["features"] = feature_payload
    if candidate.preselection is not None:
        specs["preselection"] = {
            name: candidate.preselection[name] for name in ("key", "manifest_path", "mask_path", "project")}
    for name, payload in specs.items():
        (specs_dir / f"{name}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _feature_identities(config, candidate: RenderedCandidate, feature_payload) -> dict[str, str]:
    """What each feature name means for this candidate, so equal names with other inputs never share a cache."""
    identities = _feature_identity_map_from_payloads([config.get("shared_feature_spec_template"), feature_payload])
    if candidate.data_usage_starts:
        identities["__funding_usage_starts__"] = _canonical_payload_key(candidate.data_usage_starts)
    if candidate.preselection is not None:
        identities["__preselection__"] = candidate.preselection["key"]
    if candidate.market_score_spec is not None:
        identities[candidate.market_score_spec.output_column] = (
            _canonical_payload_key(candidate.market_scores) if candidate.market_scores is not None
            else f"path:{Path(str(config['market_scores_spec_json'])).resolve()}")
    if candidate.weight_market_score_spec is not None:
        identities[candidate.weight_market_score_spec.output_column] = _canonical_payload_key(
            candidate.weight_market_scores)
    return identities


def _run_grid_candidates(config, candle_dir, source_cache_dir, out_dir, combinations, controller=None) -> None:
    """One shared evaluation path for exhaustive and adaptive candidate selection."""
    artifact_format = normalize_artifact_format(config.get("artifact_format", DEFAULT_ARTIFACT_FORMAT))
    if controller is not None and (controller.evaluations >= controller.settings["n_trials"] or not controller.pool):
        controller.stop_reason = "target_reached" if controller.evaluations >= controller.settings["n_trials"] else "exhausted"
        return
    static_market_score_spec = load_static_market_score_spec(config)
    save_run_artifacts = bool(config.get("save_run_artifacts", False))
    preselection_plans = _prepare_grid_preselection(config, source_cache_dir, out_dir, combinations)
    caches = _GridCaches(config, combinations, adaptive=controller is not None)
    warning_frames = WarningFrameCache(source_cache_dir, config.get("max_markets"))
    results: list[dict[str, Any]] = list(controller.rows) if controller is not None else []

    def render(combo) -> RenderedCandidate:
        return render_candidate(
            config, combo, source_cache_dir, static_market_score_spec=static_market_score_spec,
            preselection=None if preselection_plans is None else preselection_plans[_canonical_payload_key(combo)])

    feature_builder = CandidateFeatureBuilder(
        config,
        combinations,
        source_cache_dir,
        static_market_score_spec=static_market_score_spec,
        preselection_plans=preselection_plans,
    )
    if feature_builder.has_shared and combinations:
        # Prepare the first candidate's actual policy immediately. An unused
        # default-history copy of every shared feature can consume gigabytes.
        feature_builder.shared_variant(render(combinations[0]).data_usage_starts)

    def run(candidate: RenderedCandidate, feature_payload, usage, backtest_dir: Path, result_row) -> None:
        """Evaluate one candidate and fill its result row."""
        if feature_builder.has_shared:
            feature_frames, required_markets = feature_builder.candidate(candidate, feature_payload)
        else:
            required_markets = feature_builder.candidate_required_markets(candidate, feature_payload)
            feature_key = feature_builder.feature_key(candidate, feature_payload, required_markets)
            if feature_key not in caches.features:
                caches.features[feature_key], _ = feature_builder.candidate(candidate, feature_payload)
            feature_frames = caches.features[feature_key]
        primary_frame = next(iter(feature_frames.values()))
        result_row["feature_rows"] = int(primary_frame.notna().sum().sum())
        result_row["features_source"] = "shared" if feature_builder.has_shared else "per_run"
        warning_key, warning_frame = warning_frames.get(candidate.universe, required_markets)
        identities = _feature_identities(config, candidate, feature_payload)
        universe_key = _universe_cache_key(
            candidate.universe, identities, warning_key, primary_frame.index, backtest_payload=candidate.backtest)
        rank_namespace = (
            "grid_v2_universe_rank",
            str(source_cache_dir.resolve()),
            tuple(sorted(identities.items())),
            warning_key,
            _reference_index_key(primary_frame.index),
        )
        caches.register(usage, universe_key, rank_namespace)
        summary, weight_frame = _run_v2_backtest(
            candle_dir,
            source_cache_dir,
            feature_frames,
            warning_frame,
            required_markets,
            candidate.universe,
            candidate.weight,
            candidate.backtest,
            backtest_dir,
            caches.prices,
            max_markets=config.get("max_markets"),
            tail_hours=config.get("tail_hours"),
            compute_rolling_ir_enabled=bool(config.get("compute_rolling_ir", False)),
            print_run_summary=bool(config.get("print_run_summaries", False)),
            save_run_artifacts=save_run_artifacts,
            artifact_format=artifact_format,
            universe_cache=caches.universes,
            universe_cache_key=universe_key,
            universe_rank_cache=caches.universe_ranks,
            universe_rank_cache_namespace=rank_namespace,
            prepared_cache=caches.prepared,
            **({"preselection": candidate.preselection} if candidate.preselection is not None else {}),
        )
        result_row.update(_selection_stats(weight_frame))
        result_row["status"] = "ok"
        result_row.update(summary.to_dict())

    total_runs = len(combinations) if controller is None else controller.settings["n_trials"]
    for run_index, combo in enumerate(combinations if controller is None else controller, start=1):
        run_name = config["run_name_template"].format(**combo)
        print(f"[{run_index}/{total_runs}] {run_name}")
        specs_dir, backtest_dir = out_dir / run_name / "specs", out_dir / run_name / "backtest"
        if save_run_artifacts:
            specs_dir.mkdir(parents=True, exist_ok=True)
            backtest_dir.mkdir(parents=True, exist_ok=True)
        candidate = render(combo)
        # Shared features are identified separately; only the candidate's own payload counts here.
        feature_payload = (
            _render_value(config["feature_spec_template"], candidate.context)
            if config.get("feature_spec_template") is not None else None)
        usage = caches.usage(candidate, feature_payload)
        if save_run_artifacts:
            _write_candidate_specs(specs_dir, candidate, feature_payload)

        result_row: dict[str, Any] = {"run_name": run_name, **combo}
        if candidate.preselection is not None:
            audit = candidate.preselection["audit"]
            result_row.update(preselection_key=candidate.preselection["key"],
                              preselection_union_markets=len(audit["selected_markets"]),
                              preselection_candidate_markets=audit["candidate_markets"],
                              preselection_projection_enabled=candidate.preselection["project"])
        fatal_error = None
        try:
            run(candidate, feature_payload, usage, backtest_dir, result_row)
            print(f"[{run_index}/{total_runs}] ok: {run_name}")
        except Exception as exc:
            result_row["status"] = "bankrupt" if controller is not None and isinstance(exc, FuturesBankruptcyError) else "error"
            result_row["error"] = str(exc)
            print(f"[{run_index}/{total_runs}] error: {run_name} :: {exc}")
            if controller is not None and not isinstance(exc, FuturesBankruptcyError):
                fatal_error = exc
        finally:
            caches.release(usage)
        results.append(result_row)
        if controller is not None:
            controller.record(result_row)
        _write_grid_results(results, out_dir, config.get("grid", {}) if controller is None else None)
        if fatal_error is not None:
            raise fatal_error

    print(f"Wrote {len(results)} grid result rows to {out_dir / 'summary_results.csv'}")


def _write_grid_results(results, out_dir, grid=None):
    if not results:
        return
    result_frame = pd.DataFrame(results)
    if grid is not None:
        result_frame = _attach_plateau_air_mean(result_frame, grid)
    temporary = out_dir / "summary_results.csv.tmp"
    with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(result_frame.columns))
        writer.writeheader()
        writer.writerows(result_frame.to_dict(orient="records"))
    replace_file(temporary, out_dir / "summary_results.csv")


def _grid_input_paths(config, combinations):
    paths = set()
    templates = set()

    def visit(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"candle_dir", "daily_dir", "source_cache_dir", "benchmark_source_cache_dir",
                           "market_scores_spec_json", "contract_specs_json"} and isinstance(item, str):
                    templates.add(item)
                elif config.get("preselection") is not None and key in {"allowed_markets_file", "excluded_markets_file"} and isinstance(item, str):
                    path = Path(item)
                    templates.add(str(path if path.is_absolute() else ROOT_DIR / path))
                else:
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(config)
    for template in templates:
        if "{" not in template:
            paths.add(Path(template))
            continue
        for combo in combinations:
            context = {**combo, "run_name": config["run_name_template"].format(**combo)}
            paths.add(Path(_render_value(template, context)))
    return paths


def _run_grid_config(config, adaptive=False):
    candle_dir_value = config.get("candle_dir") or config.get("daily_dir")
    if not candle_dir_value:
        raise SystemExit("config must define candle_dir or daily_dir")
    candle_dir = Path(str(candle_dir_value))
    out_dir = Path(config.get("out_dir", "data/grid/cross_section_v2"))
    out_dir.mkdir(parents=True, exist_ok=True)
    if not adaptive and (out_dir / "search_manifest.json").exists():
        raise ValueError("out_dir contains an adaptive search; use a new out_dir for the full grid")
    combinations = [combo for combo in _grid_combinations(config.get("grid", {}))
                    if _passes_constraints(combo, config.get("constraints", []))]
    if not combinations:
        raise SystemExit("No valid grid combinations after applying constraints")
    if adaptive:
        combinations = list({_canonical_payload_key(combo): combo for combo in combinations}.values())
        names = [config["run_name_template"].format(**combo) for combo in combinations]
        if len(names) != len(set(names)):
            raise ValueError("run_name_template must uniquely identify each valid grid combination")
    source_cache_dir = _resolve_source_cache_dir(config, candle_dir, out_dir)
    if not adaptive:
        return _run_grid_candidates(config, candle_dir, source_cache_dir, out_dir, combinations)
    from lib.strategy_search_v2.samplers import open_grid_search
    with open_grid_search(config, combinations, source_cache_dir, out_dir,
                          input_paths=_grid_input_paths(config, combinations)) as controller:
        try:
            _run_grid_candidates(config, candle_dir, source_cache_dir, out_dir, combinations, controller)
        finally:
            # SQLite is authoritative, including a result saved just before CSV export failed.
            rows = [t.user_attrs["result_row"] for t in controller.study.get_trials(deepcopy=False)
                    if "result_row" in t.user_attrs]
            _write_grid_results(rows, out_dir)
    print(f"Search stopped: evaluations={controller.evaluations}/{controller.settings['n_trials']}; "
          f"reason={controller.stop_reason}")


def _is_research_config(config_path) -> bool:
    research_dir = (ROOT_DIR / "configs" / "research").resolve()
    return research_dir in Path(config_path).resolve().parents


def main() -> None:
    args = build_parser().parse_args()
    config = json.loads(Path(args.config_json).read_text(encoding="utf-8-sig"))
    research = None
    if not args.research_exp_id and _is_research_config(args.config_json):
        print("Warning: configs/research/ grid run without --research-exp-id; its cells will not be in the research DB "
              "(record them later with scripts/research/research_db_v2.py backfill)")
    if args.research_exp_id:
        from lib import research_db_v2
        research_path = Path(args.research_db or research_db_v2.DEFAULT_DB)
        if not research_path.is_file():
            raise SystemExit(f"research DB not found: {research_path}")
        research = research_db_v2.connect(research_path)
        if research.execute("SELECT 1 FROM experiments WHERE exp_id = ?", (args.research_exp_id,)).fetchone() is None:
            research.close()
            raise SystemExit(f"unknown research experiment {args.research_exp_id}; preregister it first")
    adaptive = False
    if "search" in config:
        from lib.strategy_search_v2.samplers import exclusive_run, grid_search_settings
        adaptive = grid_search_settings(config)["sampler"] != "grid"
    if adaptive:
        out_dir = Path(config.get("out_dir", "data/grid/cross_section_v2"))
        with exclusive_run(out_dir):
            _run_grid_config(config, adaptive=True)
    else:
        _run_grid_config(config)
    if research is not None:
        out_dir = Path(config.get("out_dir", "data/grid/cross_section_v2"))
        try:
            result = research_db_v2.record_cells(research, args.research_exp_id, out_dir, config_path=args.config_json)
            for name, reason in result["skipped"].items():
                print(f"Research DB: skipped {name}: {reason}")
            print(f"Research DB: {len(result['written'])} cells recorded for {args.research_exp_id} "
                  f"({research_db_v2.bar_summary(research, args.research_exp_id)}); "
                  f"if this failed, rerun with scripts/research/research_db_v2.py backfill")
        finally:
            research.close()


if __name__ == "__main__":
    limit_research_memory()
    main()
