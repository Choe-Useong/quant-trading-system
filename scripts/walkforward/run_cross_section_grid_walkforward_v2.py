#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path
from typing import Any

import pandas as pd

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib.spec_io import (
    load_strategy_sleeves_from_payload,
    load_universe_spec_from_payload,
    load_weight_spec_from_payload,
)
from lib.universe_v2 import build_universe_mask_v2, holding_selection_start, validate_holding_selection_config
from lib.backtest_engine_v2 import apply_observed_universe_policy_v2
from lib.weights_v2 import build_weight_frame_v2, is_change_only_weight_output, to_change_only_target_frame
from lib.candidate_targets_v2 import (
    _grid_combinations,
    _passes_constraints,
    _canonical_payload_key,
    _prune_inactive_target_columns,
    _render_value,
    _render_backtest_payload,
    CandidateFeatureBuilder,
    RenderedCandidate,
    WarningFrameCache,
    _build_strategy_sleeve_parts,
    _config_uses_strategy_sleeves,
    _strategy_sleeve_metadata,
    _strategy_sleeve_request_frame,
    _validate_strategy_sleeve_run,
    load_static_market_score_spec,
    render_candidate,
)
from scripts.run_cross_section_grid_v2 import (
    _prepare_grid_preselection,
    _preselection_universe_frames,
    _resolve_source_cache_dir,
)
from lib.backtest_run_v2 import RunSettings, load_run_prices, run_and_summarize
from lib.performance_v2 import (
    anchor_initial_cash,
    benchmark_comparison_period_summary,
    benchmark_summary,
    build_benchmark_comparison_curves,
    compute_annualized_return,
    compute_benchmark_regression_stats,
    compute_cvar_sharpe_ratio,
    compute_drawdown_recovery_stats,
    compute_information_ratio,
    compute_martin_ratio,
    compute_max_drawdown_pct,
    compute_modified_sharpe_ratio,
    compute_annualized_volatility_pct,
    compute_recent_1y_stats,
    compute_recent_2y_stats,
    compute_recent_extra_period_stats,
    compute_return_series,
    compute_sharpe_ratio,
    compute_sortino_ratio,
    compute_ulcer_index_pct,
    infer_timeframe,
    load_price_frame,
    resolve_periods_per_year,
    resolve_risk_free_returns,
    trim_frames_to_first_weight,
)
from lib.storage import limit_research_memory


class _CandidateFeatureCache:
    """Candidate feature dicts kept until a budget is full, never evicted.

    Folds visit candidates in the same order, so an evicting LRU smaller than
    the candidate set would miss every time; filling once keeps the first
    candidates that fit for every fold. The budget counts frames not shared
    with other candidates. None means no limit.
    """

    def __init__(self, max_bytes: int | None) -> None:
        self.max_bytes = max_bytes
        self._items: dict = {}
        self.size_bytes = 0

    def get(self, key):
        return self._items.get(key)

    def put(self, key, frames: dict[str, pd.DataFrame], own_bytes: int) -> None:
        if key in self._items:
            return
        if self.max_bytes is not None and self.size_bytes + own_bytes > self.max_bytes:
            return
        self._items[key] = frames
        self.size_bytes += own_bytes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run walk-forward validation for a v2 cross-sectional grid config.")
    parser.add_argument("--grid-config-json", required=True, help="v2 grid configuration JSON path")
    parser.add_argument("--out-dir", required=True, help="Directory to write fold and summary CSVs")
    parser.add_argument("--is-months", type=int, default=24, help="In-sample months")
    parser.add_argument("--oos-months", type=int, default=12, help="Out-of-sample months")
    parser.add_argument("--step-months", type=int, default=6, help="Step months")
    parser.add_argument(
        "--window-mode",
        choices=("rolling", "expanding"),
        default="rolling",
        help="Use a fixed rolling IS window or an expanding IS window anchored at the first timestamp",
    )
    parser.add_argument(
        "--ranking-metric",
        default="Annualized Information Ratio",
        help="IS metric used to choose each fold winner",
    )
    parser.add_argument(
        "--candidate-feature-cache-mb",
        type=float,
        default=1024.0,
        help=(
            "Memory budget for candidate-specific feature frames reused across folds "
            "(shared features are held once regardless). Candidates beyond the budget are "
            "rebuilt in every fold; results do not change. strategy_sleeves configs keep "
            "every candidate (the sleeve part cache keys on frame identity)."
        ),
    )
    return parser


def _safe_float(value: Any) -> float:
    if value in ("", None):
        return float("nan")
    return float(value)


def _summarize_candidates(
    frame: pd.DataFrame,
    winners_frame: pd.DataFrame,
    ranking_metric: str,
) -> pd.DataFrame:
    summary_rows: list[dict[str, Any]] = []
    winner_counts_by_asset_candidate: dict[tuple[str, str], int] = defaultdict(int)
    winner_shares_by_asset_candidate: dict[tuple[str, str], float] = {}
    for asset, asset_winners in winners_frame.groupby("asset"):
        asset_fold_count = int(len(asset_winners))
        asset_counter = Counter(asset_winners["winner_label"])
        for candidate_label, count in asset_counter.items():
            key = (asset, candidate_label)
            winner_counts_by_asset_candidate[key] = count
            winner_shares_by_asset_candidate[key] = count / asset_fold_count if asset_fold_count else float("nan")
    for (asset, candidate_label), candidate_frame in frame.groupby(["asset", "candidate_label"]):
        oos_air = pd.to_numeric(candidate_frame["oos_Annualized Information Ratio"], errors="coerce")
        oos_cagr = pd.to_numeric(candidate_frame["oos_CAGR [%]"], errors="coerce")
        oos_mdd = pd.to_numeric(candidate_frame["oos_Max Drawdown [%]"], errors="coerce")
        oos_recovery = pd.to_numeric(candidate_frame["oos_Longest Peak-to-Recovery Bars"], errors="coerce")
        is_metric = pd.to_numeric(candidate_frame[f"is_{ranking_metric}"], errors="coerce")
        winner_key = (asset, candidate_label)
        summary_rows.append(
            {
                "asset": asset,
                "candidate_label": candidate_label,
                "fold_count": int(len(candidate_frame)),
                "winner_count": winner_counts_by_asset_candidate.get(winner_key, 0),
                "winner_share": winner_shares_by_asset_candidate.get(winner_key, 0.0),
                f"median_is_{ranking_metric}": is_metric.median(),
                f"mean_is_{ranking_metric}": is_metric.mean(),
                "median_oos_air": oos_air.median(),
                "mean_oos_air": oos_air.mean(),
                "worst_oos_air": oos_air.min(),
                "best_oos_air": oos_air.max(),
                "oos_air_positive_ratio": oos_air.gt(0).mean(),
                "median_oos_cagr_pct": oos_cagr.median(),
                "mean_oos_cagr_pct": oos_cagr.mean(),
                "best_oos_cagr_pct": oos_cagr.max(),
                "worst_oos_mdd_pct": oos_mdd.max(),
                "median_oos_longest_recovery_bars": oos_recovery.median(),
                "mean_oos_longest_recovery_bars": oos_recovery.mean(),
            }
        )
    return pd.DataFrame(summary_rows)


def _summarize_winners(frame: pd.DataFrame, ranking_metric: str) -> pd.DataFrame:
    summary_rows: list[dict[str, Any]] = []
    for asset, asset_frame in frame.groupby("asset"):
        winner_counter = Counter(asset_frame["winner_label"])
        oos_air = pd.to_numeric(asset_frame["oos_Annualized Information Ratio"], errors="coerce")
        oos_cagr = pd.to_numeric(asset_frame["oos_CAGR [%]"], errors="coerce")
        oos_mdd = pd.to_numeric(asset_frame["oos_Max Drawdown [%]"], errors="coerce")
        oos_recovery = pd.to_numeric(asset_frame["oos_Longest Peak-to-Recovery Bars"], errors="coerce")
        fold_count = int(len(asset_frame))
        top_winner_label, top_winner_count = winner_counter.most_common(1)[0]
        winner_shares = {label: count / fold_count for label, count in winner_counter.items()}
        summary_rows.append(
            {
                "asset": asset,
                "fold_count": fold_count,
                "median_oos_air": oos_air.median(),
                "mean_oos_air": oos_air.mean(),
                "worst_oos_air": oos_air.min(),
                "best_oos_air": oos_air.max(),
                "oos_air_positive_ratio": oos_air.gt(0).mean(),
                "median_oos_cagr_pct": oos_cagr.median(),
                "mean_oos_cagr_pct": oos_cagr.mean(),
                "best_oos_cagr_pct": oos_cagr.max(),
                "worst_oos_mdd_pct": oos_mdd.max(),
                "median_oos_longest_recovery_bars": oos_recovery.median(),
                "mean_oos_longest_recovery_bars": oos_recovery.mean(),
                "ranking_metric": ranking_metric,
                "top_winner_label": top_winner_label,
                "top_winner_count": top_winner_count,
                "top_winner_share": top_winner_count / fold_count,
                "winner_counts": json.dumps(dict(winner_counter), ensure_ascii=False),
                "winner_shares": json.dumps(winner_shares, ensure_ascii=False),
            }
        )
    return pd.DataFrame(summary_rows)


def _available_timestamps(price_frame: pd.DataFrame, market: str) -> pd.DatetimeIndex:
    if market not in price_frame.columns:
        return pd.DatetimeIndex([])
    series = pd.to_numeric(price_frame[market], errors="coerce").dropna()
    return pd.DatetimeIndex(series.index)


def _available_any_timestamps(price_frame: pd.DataFrame) -> pd.DatetimeIndex:
    if price_frame.empty:
        return pd.DatetimeIndex([])
    mask = price_frame.notna().any(axis=1)
    return pd.DatetimeIndex(price_frame.index[mask])


def _trim_validation_timestamps(
    timestamps: pd.DatetimeIndex,
    vectorbt_payloads: list[dict[str, Any]],
) -> pd.DatetimeIndex:
    """Apply configured timestamp starts before dividing a family into periods.

    Features retain their full warmup history. If candidates specify different
    starts, use the latest one so every candidate shares the evaluation period.
    Other trim modes retain their existing per-backtest behavior.
    """
    configured_starts: list[pd.Timestamp] = []
    for payload in vectorbt_payloads:
        if str(payload.get("trim_start_mode", "none")) != "timestamp":
            continue
        value = payload.get("trim_start_timestamp")
        if value is None:
            raise ValueError("trim_start_mode='timestamp' requires vectorbt_spec.trim_start_timestamp")
        start = pd.Timestamp(str(value))
        if pd.isna(start):
            raise ValueError("trim_start_timestamp must be a valid timestamp")
        configured_starts.append(start)
    if not configured_starts:
        return timestamps
    return timestamps[timestamps >= max(configured_starts)]


def _build_folds(
    timestamps: pd.DatetimeIndex,
    is_months: int,
    oos_months: int,
    step_months: int,
    window_mode: str,
) -> list[dict[str, pd.Timestamp]]:
    if timestamps.empty:
        return []
    folds: list[dict[str, pd.Timestamp]] = []
    initial_start = pd.Timestamp(timestamps.min())
    current_start = initial_start
    max_timestamp = pd.Timestamp(timestamps.max())
    while True:
        is_end = current_start + pd.DateOffset(months=is_months)
        oos_end = is_end + pd.DateOffset(months=oos_months)
        if oos_end > max_timestamp:
            break
        folds.append(
            {
                "is_start": initial_start if window_mode == "expanding" else current_start,
                "is_end": is_end,
                "oos_start": is_end,
                "oos_end": oos_end,
            }
        )
        current_start = current_start + pd.DateOffset(months=step_months)
    return folds


def _seed_window_start(eval_weight_frame: pd.DataFrame, weight_frame: pd.DataFrame) -> pd.DataFrame:
    """A window starts with an empty book. Where its first row keeps holdings
    (NaN), request the latest target each market had by then, so the window
    enters the portfolio the strategy holds instead of waiting in cash for the
    next rebalance (change_only output already resolves holds before slicing)."""
    if eval_weight_frame.empty:
        return eval_weight_frame
    first_row = eval_weight_frame.iloc[0]
    if not bool(first_row.isna().any()):
        return eval_weight_frame
    history = weight_frame.loc[weight_frame.index <= eval_weight_frame.index[0], eval_weight_frame.columns]
    if history.empty:
        return eval_weight_frame
    latest = history.ffill().iloc[-1]
    seeded = eval_weight_frame.copy()
    seeded.iloc[0] = first_row.fillna(latest).to_numpy(dtype=float)
    return seeded


def _run_v2_backtest_window(
    candle_dir: Path,
    source_cache_dir: Path,
    feature_frames: dict[str, pd.DataFrame],
    warning_frame: pd.DataFrame,
    required_feature_markets: list[str] | None,
    universe_payload: dict[str, Any],
    weight_payload: dict[str, Any],
    vectorbt_payload: dict[str, Any],
    price_frame_cache: dict[tuple[str, str, str, tuple[str, ...], int | None], pd.DataFrame],
    max_markets: int | None,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp,
    *,
    trim_start_mode: str | None = None,
    include_curves: bool = False,
    preselection: dict | None = None,
    sleeve_part_cache: dict | None = None,
    weight_frame_cache: dict | None = None,
) -> dict[str, Any]:
    """weight_frame_cache must be scoped to one candidate (same feature frames,
    warning frame, weight payload and preselection); it reuses the full-history
    universe and weights between windows whose effective universe spec matches."""
    sleeves = load_strategy_sleeves_from_payload(weight_payload)
    sleeve_parts = None
    if sleeves is not None:
        _validate_strategy_sleeve_run(vectorbt_payload, preselection)
        universe_spec = load_universe_spec_from_payload(universe_payload)
        weight_spec = None
        reference_index = next(iter(feature_frames.values())).index
        aligned_warning_frame = warning_frame.reindex(index=reference_index)
        eval_index = reference_index[(reference_index >= eval_start) & (reference_index < eval_end)]
        # Same window rules as one strategy: observed policy on the window,
        # holding books start empty at the window and ignore later exits.
        sleeve_parts, data_exclusions = _build_strategy_sleeve_parts(
            source_cache_dir, feature_frames, aligned_warning_frame, universe_payload, sleeves, vectorbt_payload,
            policy_index=eval_index, holding_eval_start=eval_start, holding_eval_end=eval_end,
            trim_start_mode=trim_start_mode, part_cache=sleeve_part_cache,
            cache_owner=(feature_frames, warning_frame))
        # The window book starts empty: markets with no nonzero request in the
        # window cannot trade here, as in the pruned single-strategy path.
        eval_weight_frame = _prune_inactive_target_columns(
            _strategy_sleeve_request_frame(sleeve_parts, eval_start, eval_end))
        weight_frame = eval_weight_frame
        change_only_weights = False
    else:
        universe_spec = load_universe_spec_from_payload(universe_payload)
        weight_spec = load_weight_spec_from_payload(weight_payload)
        validate_holding_selection_config(universe_spec, weight_spec, vectorbt_payload)

        reference_index = next(iter(feature_frames.values())).index
        aligned_warning_frame = warning_frame.reindex(index=reference_index)
        eval_index = reference_index[(reference_index >= eval_start) & (reference_index < eval_end)]
        universe_spec, data_exclusions = apply_observed_universe_policy_v2(
            source_cache_dir, eval_index, next(iter(feature_frames.values())).columns, universe_spec, vectorbt_payload,
            required_markets=[weight_spec.hedge.market] if weight_spec.hedge is not None else ())
        change_only_weights = is_change_only_weight_output(weight_spec)
        # Without holding, universe and weights use the full history and do not
        # depend on the window, so windows with the same effective spec share them.
        cache_key = None
        if weight_frame_cache is not None and universe_spec.holding is None:
            cache_key = (universe_spec, json.dumps(weight_payload, ensure_ascii=False, sort_keys=True, default=str))
            try:
                hash(cache_key)
            except TypeError:
                cache_key = None
        weight_frame = weight_frame_cache.get(cache_key) if cache_key is not None else None
        if weight_frame is None:
            universe_frames = _preselection_universe_frames(feature_frames, universe_spec, preselection)
            selection_start = None
            if universe_spec.holding is not None:
                selection_start = holding_selection_start(vectorbt_payload, eval_start=eval_start,
                                                          trim_start_mode=trim_start_mode)
                # The evaluation book starts empty. Future exit gaps outside this fold
                # must not influence (or abort) its target generation.
                universe_frames = {name: frame.loc[frame.index < eval_end] for name, frame in universe_frames.items()}
            universe_result = build_universe_mask_v2(universe_frames, aligned_warning_frame, universe_spec,
                                                   selection_start=selection_start)
            weight_frame = build_weight_frame_v2(universe_result.selection_mask, weight_spec, feature_frames,
                                               base_eligible_mask=universe_result.base_eligible_mask)
            if change_only_weights:
                weight_frame = weight_frame.ffill().fillna(0.0)
            if cache_key is not None:
                weight_frame_cache[cache_key] = weight_frame
        eval_weight_frame = weight_frame.loc[(weight_frame.index >= eval_start) & (weight_frame.index < eval_end)]
        if change_only_weights:
            eval_weight_frame = to_change_only_target_frame(eval_weight_frame, scope=weight_spec.change_only_scope)
        elif universe_spec.holding is None:
            eval_weight_frame = _seed_window_start(eval_weight_frame, weight_frame)
    if eval_weight_frame.empty or not bool(eval_weight_frame.notna().any(axis=1).any()):
        return {"status": "empty_weights"}

    settings = RunSettings.from_payload(vectorbt_payload, candle_dir, source_cache_dir)
    # Windows request different active markets; slices of one cached superset
    # keep one full-history frame instead of one per window.
    eval_weight_frame, price_frame, benchmark_price_frame = load_run_prices(
        settings, vectorbt_payload, eval_weight_frame, universe_spec=universe_spec, weight_spec=weight_spec,
        sleeve_markets=None if sleeve_parts is None else list(eval_weight_frame.columns),
        price_frame_cache=price_frame_cache, max_markets=max_markets)

    eval_price_frame = price_frame.loc[(price_frame.index >= eval_start) & (price_frame.index < eval_end)]
    eval_benchmark_price_frame = None
    if benchmark_price_frame is not None:
        eval_benchmark_price_frame = benchmark_price_frame.loc[
            (benchmark_price_frame.index >= eval_start) & (benchmark_price_frame.index < eval_end)
        ]
    if eval_price_frame.empty:
        return {"status": "empty_prices"}

    effective_trim_start_mode = (
        str(vectorbt_payload.get("trim_start_mode", "none"))
        if trim_start_mode is None
        else str(trim_start_mode)
    )
    trimmed_start_timestamp = None
    if effective_trim_start_mode == "timestamp":
        trim_start_timestamp_value = vectorbt_payload.get("trim_start_timestamp")
        if trim_start_timestamp_value is None:
            raise ValueError("trim_start_mode='timestamp' requires vectorbt_spec.trim_start_timestamp")
        configured_start = pd.Timestamp(str(trim_start_timestamp_value))
        effective_start = max(pd.Timestamp(eval_start), configured_start)
        eval_price_frame = eval_price_frame.loc[eval_price_frame.index >= effective_start]
        eval_weight_frame = eval_weight_frame.loc[eval_weight_frame.index >= effective_start]
        if eval_benchmark_price_frame is not None:
            eval_benchmark_price_frame = eval_benchmark_price_frame.loc[
                eval_benchmark_price_frame.index >= effective_start
            ]
        if change_only_weights:
            eval_weight_frame = weight_frame.loc[
                (weight_frame.index >= effective_start) & (weight_frame.index < eval_end),
                eval_weight_frame.columns,
            ]
            eval_weight_frame = to_change_only_target_frame(eval_weight_frame, scope=weight_spec.change_only_scope)
        elif sleeve_parts is None and universe_spec.holding is None:
            eval_weight_frame = _seed_window_start(eval_weight_frame, weight_frame)
        trimmed_start_timestamp = effective_start
        if eval_price_frame.empty or eval_weight_frame.empty:
            return {"status": "empty_weights"}
    elif effective_trim_start_mode != "none":
        eval_price_frame, eval_weight_frame, trimmed_start_timestamp = trim_frames_to_first_weight(
            eval_price_frame,
            eval_weight_frame,
            mode=effective_trim_start_mode,
        )
        if change_only_weights:
            eval_weight_frame = to_change_only_target_frame(
                eval_weight_frame.ffill().fillna(0.0), scope=weight_spec.change_only_scope)
        if eval_price_frame.empty or eval_weight_frame.empty:
            return {"status": "empty_weights"}
    if sleeve_parts is not None and effective_trim_start_mode != "none":
        # Rebuild from the trimmed first row so each sleeve's change_only output
        # starts there, as the single-strategy path re-converts after trimming.
        if eval_weight_frame.empty:
            return {"status": "empty_weights"}
        eval_weight_frame = _strategy_sleeve_request_frame(
            sleeve_parts, eval_weight_frame.index.min(), eval_end).loc[:, eval_weight_frame.columns]

    run = run_and_summarize(
        # Windows do not report factor regression columns.
        replace(settings, factor_regression=None),
        vectorbt_payload, eval_price_frame, eval_weight_frame, eval_benchmark_price_frame,
        feature_frames=feature_frames, data_exclusions=data_exclusions,
        trim_start_mode=effective_trim_start_mode, trimmed_start_timestamp=trimmed_start_timestamp,
        rolling_ir=None,
        strategy_sleeves=None if sleeve_parts is None else _strategy_sleeve_metadata(sleeve_parts),
    )
    result = {"status": "ok"}
    result.update(run.summary.to_dict())
    if preselection is not None:
        result.update({"Preselection Key": preselection["key"],
                       "Preselection Manifest": preselection["manifest_path"],
                       "Preselection Projection Enabled": preselection["project"]})
    if include_curves:
        result["_equity_curve"] = run.equity_curve
        result["_benchmark_curve"] = run.benchmark_curve
        result["_init_cash"] = settings.init_cash
        # A single-market benchmark is one price series, so stitching can carry
        # it across window boundaries; portfolio benchmarks are rebuilt per window.
        if settings.benchmark_mode == "single_market":
            source = benchmark_price_frame if benchmark_price_frame is not None else price_frame
            result["_benchmark_price_series"] = pd.to_numeric(source[settings.benchmark_market], errors="coerce").dropna()
    return result


def _winner_deployment_segments(fold_winner_frame: pd.DataFrame) -> list[dict[str, Any]]:
    if fold_winner_frame.empty:
        return []
    winners = fold_winner_frame.copy()
    winners["oos_start_ts"] = pd.to_datetime(winners["oos_start"], utc=False)
    winners["oos_end_ts"] = pd.to_datetime(winners["oos_end"], utc=False)
    winners = winners.sort_values("oos_start_ts").reset_index(drop=True)

    segments: list[dict[str, Any]] = []
    for idx, row in winners.iterrows():
        deploy_start = pd.Timestamp(row["oos_start_ts"])
        deploy_end = pd.Timestamp(row["oos_end_ts"])
        if idx + 1 < len(winners):
            next_start = pd.Timestamp(winners.loc[idx + 1, "oos_start_ts"])
            if next_start < deploy_end:
                deploy_end = next_start
        if deploy_end <= deploy_start:
            continue
        segment = row.drop(labels=["oos_start_ts", "oos_end_ts"]).to_dict()
        segment["deploy_start"] = deploy_start
        segment["deploy_end"] = deploy_end
        segments.append(segment)
    return segments


def _stitch_curves(
    curves: list[pd.Series],
    *,
    init_cash: float,
    name: str,
    first_returns: list[float | None] | None = None,
) -> pd.Series:
    """Chain window curves by returns. Each window's first return is 0 unless
    first_returns gives the change into that window (entry costs for the
    strategy, the boundary-day move for a single-market benchmark)."""
    if not curves:
        return pd.Series(dtype=float, name=name)
    stitched_returns: list[pd.Series] = []
    for idx, curve in enumerate(curves):
        returns = compute_return_series(curve)
        first_return = first_returns[idx] if first_returns is not None else None
        if first_return is not None and not returns.empty:
            returns.iloc[0] = float(first_return)
        stitched_returns.append(returns)
    stitched_return_series = pd.concat(stitched_returns).sort_index()
    stitched_curve = ((1.0 + stitched_return_series).cumprod()) * init_cash
    stitched_curve.name = name
    return stitched_curve


def _build_stitched_summary(
    equity_curve: pd.Series,
    benchmark_curve: pd.Series,
    *,
    init_cash: float,
    benchmark_label: str,
    benchmark_mode: str,
    periods_per_year: int,
    segment_count: int,
    risk_free_rate: object = None,
) -> pd.Series:
    # Strategy metrics start from init_cash so the first window's entry cost
    # counts (same anchor as strategy_performance_summary).
    anchored_curve = anchor_initial_cash(equity_curve, init_cash)
    strategy_returns = compute_return_series(anchored_curve).iloc[1:]
    comparison_equity_curve, aligned_benchmark_curve = build_benchmark_comparison_curves(
        equity_curve,
        benchmark_curve,
        init_cash,
    )
    comparison_strategy_returns = compute_return_series(comparison_equity_curve)
    benchmark_returns = compute_return_series(aligned_benchmark_curve)
    risk_free_returns, risk_free_stats = resolve_risk_free_returns(
        risk_free_rate,
        equity_curve.index.union(aligned_benchmark_curve.index),
        periods_per_year,
    )
    summary = pd.Series(
        {
            "Start Value": float(init_cash),
            "End Value": float(equity_curve.iloc[-1]),
            "Total Return [%]": ((float(equity_curve.iloc[-1]) / float(init_cash)) - 1.0) * 100.0,
            "CAGR [%]": compute_annualized_return(anchored_curve, annualization_factor=periods_per_year) * 100.0,
            "Max Drawdown [%]": compute_max_drawdown_pct(anchored_curve),
            "Sharpe Ratio": compute_sharpe_ratio(
                strategy_returns, annualization_factor=periods_per_year, risk_free=risk_free_returns),
            "Modified Sharpe Ratio": compute_modified_sharpe_ratio(
                strategy_returns, annualization_factor=periods_per_year, risk_free=risk_free_returns),
            "Annualized Volatility [%]": compute_annualized_volatility_pct(
                strategy_returns, annualization_factor=periods_per_year),
            "CVaR 5% Sharpe": compute_cvar_sharpe_ratio(
                strategy_returns,
                annualization_factor=periods_per_year,
                alpha=0.05,
            ),
            "Ulcer Index [%]": compute_ulcer_index_pct(anchored_curve),
            "Martin Ratio": compute_martin_ratio(
                anchored_curve,
                annualization_factor=periods_per_year,
            ),
            "Sortino Ratio": compute_sortino_ratio(
                strategy_returns, annualization_factor=periods_per_year, risk_free=risk_free_returns),
            "Deployment Segment Count": float(segment_count),
        }
    )
    max_drawdown_pct = float(summary["Max Drawdown [%]"])
    cagr = float(summary["CAGR [%]"]) / 100.0
    summary.loc["Calmar Ratio"] = float("nan") if max_drawdown_pct == 0.0 else cagr / (abs(max_drawdown_pct) / 100.0)
    summary = pd.concat(
        [
            summary,
            benchmark_comparison_period_summary(
                comparison_equity_curve,
                annualization_factor=periods_per_year,
            ),
            benchmark_summary(
                aligned_benchmark_curve,
                init_cash,
                benchmark_label,
                annualization_factor=periods_per_year,
                benchmark_mode=benchmark_mode,
                risk_free=risk_free_returns,
            ),
            compute_information_ratio(
                comparison_strategy_returns,
                benchmark_returns,
                annualization_factor=periods_per_year,
            ),
            compute_benchmark_regression_stats(
                comparison_strategy_returns,
                benchmark_returns,
                annualization_factor=periods_per_year,
                risk_free=risk_free_returns,
            ),
            compute_recent_1y_stats(
                comparison_equity_curve,
                aligned_benchmark_curve,
                annualization_factor=periods_per_year,
            ),
            compute_recent_2y_stats(
                comparison_equity_curve,
                aligned_benchmark_curve,
                annualization_factor=periods_per_year,
            ),
            compute_recent_extra_period_stats(
                comparison_equity_curve,
                aligned_benchmark_curve,
                annualization_factor=periods_per_year,
            ),
            risk_free_stats,
            compute_drawdown_recovery_stats(equity_curve),
        ]
    )
    return summary


class _CandidateEvaluator:
    """Everything a candidate's window backtests share: features, warnings, prices and sleeve parts."""

    def __init__(self, config, combinations, candle_dir, source_cache_dir, preselection_plans, cache_mb: float) -> None:
        self.config = config
        self.by_name = {config["run_name_template"].format(**combo): combo for combo in combinations}
        self.candle_dir = candle_dir
        self.source_cache_dir = source_cache_dir
        self.preselection_plans = preselection_plans
        self.static_market_score_spec = load_static_market_score_spec(config)
        self.prices: dict[tuple[str, str, str, tuple[str, ...], int | None], pd.DataFrame] = {}
        self.warnings = WarningFrameCache(source_cache_dir, config.get("max_markets"))
        # strategy_sleeves: full-history sleeve targets are reused across folds and
        # deploy segments, and only features some candidate consumes are kept.
        self.sleeve_parts: dict | None = {} if _config_uses_strategy_sleeves(config, combinations) else None
        # Shared features are built once (grid rule) and only consumed outputs are
        # kept; candidate-specific frames are cached within a memory budget.
        self.builder = CandidateFeatureBuilder(
            config,
            combinations,
            source_cache_dir,
            static_market_score_spec=self.static_market_score_spec,
            preselection_plans=preselection_plans,
        )
        self.features = _CandidateFeatureCache(
            None if self.sleeve_parts is not None else int(max(cache_mb, 0.0) * 1024 * 1024))

    def render(self, combo) -> RenderedCandidate:
        plans = self.preselection_plans
        return render_candidate(
            self.config, combo, self.source_cache_dir, static_market_score_spec=self.static_market_score_spec,
            preselection=None if plans is None else plans[_canonical_payload_key(combo)])

    def _features(self, candidate: RenderedCandidate):
        payload = self.builder.candidate_feature_payload(candidate.context)
        required_markets = self.builder.candidate_required_markets(candidate, payload)
        key = self.builder.feature_key(candidate, payload, required_markets)
        frames = self.features.get(key)
        if frames is None:
            frames, built_markets = self.builder.candidate(candidate, payload)
            if built_markets != required_markets:
                raise RuntimeError("candidate feature markets changed between planning and build")
            shared_ids = (
                {id(frame) for frame in self.builder.shared_variant(candidate.data_usage_starts).values()}
                if self.builder.has_shared else set()
            )
            own_bytes = int(sum(
                frame.memory_usage(index=True, deep=True).sum()
                for frame in frames.values() if id(frame) not in shared_ids))
            self.features.put(key, frames, own_bytes)
        return frames, required_markets

    def windows(self, candidate: RenderedCandidate):
        """A function that backtests this candidate between two dates."""
        frames, required_markets = self._features(candidate)
        _, warning_frame = self.warnings.get(candidate.universe, required_markets)

        def run(start, end, **options) -> dict[str, Any]:
            return _run_v2_backtest_window(
                self.candle_dir,
                self.source_cache_dir,
                frames,
                warning_frame,
                required_markets,
                candidate.universe,
                candidate.weight,
                candidate.backtest,
                self.prices,
                self.config.get("max_markets"),
                eval_start=start,
                eval_end=end,
                sleeve_part_cache=self.sleeve_parts,
                **options,
                **({"preselection": candidate.preselection} if candidate.preselection is not None else {}),
            )

        return run


def _evaluation_timestamps(config, combinations, candle_dir, source_cache_dir, primary_market, *, preselected):
    """Dates the folds are cut from: the first candidate's market, or any market when it has no prices."""
    payloads = [
        _render_backtest_payload(config, {**combo, "run_name": config["run_name_template"].format(**combo)})
        for combo in combinations]
    max_markets = config.get("max_markets")

    def prices(markets):
        return load_price_frame(
            candle_dir,
            str(payloads[0].get("price_column", "trade_price")),
            load_mode="wide",
            source_cache_dir=source_cache_dir,
            market_columns=markets,
        )

    frame = prices([primary_market])
    if preselected and not (config.get("tail_hours") or 0) > 0:
        timestamps = pd.DatetimeIndex(frame.index)
    else:
        timestamps = _available_timestamps(frame, primary_market)
    if timestamps.empty:
        frame = prices(None)
        if max_markets is not None:
            frame = frame.reindex(columns=sorted(frame.columns)[:max_markets])
        timestamps = _available_any_timestamps(frame)
    return _trim_validation_timestamps(timestamps, payloads)


def _evaluate_folds(evaluator: _CandidateEvaluator, combinations, folds, primary_market) -> list[list[dict[str, Any]]]:
    """In-sample and out-of-sample results of every candidate, one list per fold.

    Candidates run outermost so one candidate's full-history universe and
    weights serve all of its fold windows; rows keep the fold-major order.
    """
    rows_by_fold: list[list[dict[str, Any]]] = [[] for _ in folds]
    for combo_idx, combo in enumerate(combinations, start=1):
        candidate = evaluator.render(combo)
        run_window = evaluator.windows(candidate)
        print(f"[{combo_idx}/{len(combinations)}] {candidate.run_name}")
        weight_frame_cache: dict = {}
        for fold_idx, fold in enumerate(folds, start=1):
            row = {
                "asset": primary_market,
                "fold": f"fold_{fold_idx:02d}",
                "candidate_label": candidate.run_name,
                **{name: fold[name].isoformat() for name in ("is_start", "is_end", "oos_start", "oos_end")},
                **combo,
            }
            for prefix in ("is", "oos"):
                result = run_window(
                    fold[f"{prefix}_start"], fold[f"{prefix}_end"], weight_frame_cache=weight_frame_cache)
                row[f"{prefix}_status"] = result.get("status", "")
                row.update({f"{prefix}_{key}": value for key, value in result.items() if key != "status"})
            rows_by_fold[fold_idx - 1].append(row)
        del run_window, weight_frame_cache  # Free this candidate before the next one is built.
    return rows_by_fold


def _fold_winners(rows_by_fold, ranking_metric, primary_market, combo_keys) -> list[dict[str, Any]]:
    """The best in-sample candidate of each fold."""
    fold_winner_rows: list[dict[str, Any]] = []
    for fold_idx, candidate_rows_for_fold in enumerate(rows_by_fold, start=1):
        fold_label = f"fold_{fold_idx:02d}"
        ok_is_rows = [
            row
            for row in candidate_rows_for_fold
            if row.get("is_status") == "ok" and pd.notna(_safe_float(row.get(f"is_{ranking_metric}")))
        ]
        if not ok_is_rows:
            continue
        winner = max(ok_is_rows, key=lambda row: _safe_float(row.get(f"is_{ranking_metric}")))
        fold_winner_rows.append(
            {
                "asset": primary_market,
                "fold": fold_label,
                "winner_label": winner["candidate_label"],
                "is_start": winner["is_start"],
                "is_end": winner["is_end"],
                "oos_start": winner["oos_start"],
                "oos_end": winner["oos_end"],
                f"is_{ranking_metric}": winner.get(f"is_{ranking_metric}"),
                "is_CAGR [%]": winner.get("is_CAGR [%]"),
                "is_Max Drawdown [%]": winner.get("is_Max Drawdown [%]"),
                "oos_Annualized Information Ratio": winner.get("oos_Annualized Information Ratio"),
                "oos_CAGR [%]": winner.get("oos_CAGR [%]"),
                "oos_Max Drawdown [%]": winner.get("oos_Max Drawdown [%]"),
                "oos_Longest Peak-to-Recovery Bars": winner.get("oos_Longest Peak-to-Recovery Bars"),
                **{key: winner.get(key) for key in combo_keys},
            }
        )

    return fold_winner_rows


def _write_stitched_oos(evaluator: _CandidateEvaluator, fold_winners, benchmark_payload, out_dir) -> None:
    """Deploy each fold's winner until the next one and join the out-of-sample curves.

    benchmark_payload is the first candidate's backtest spec; it sets cash and benchmark of the joined curve.
    """
    stitched_equity_segments: list[pd.Series] = []
    stitched_benchmark_segments: list[pd.Series] = []
    equity_first_returns: list[float | None] = []
    benchmark_first_returns: list[float | None] = []
    previous_segment_end: pd.Timestamp | None = None
    for segment in _winner_deployment_segments(fold_winners):
        candidate = evaluator.render(evaluator.by_name[str(segment["winner_label"])])
        segment_result = evaluator.windows(candidate)(
            pd.Timestamp(segment["deploy_start"]), pd.Timestamp(segment["deploy_end"]),
            trim_start_mode="none", include_curves=True)
        if segment_result.get("status") != "ok":
            previous_segment_end = None
            continue
        equity_segment = segment_result["_equity_curve"]
        benchmark_segment = segment_result["_benchmark_curve"]
        # Strategy windows start from cash: count the move from init_cash to
        # the first value (entry fees and slippage).
        equity_first_returns.append(float(equity_segment.iloc[0]) / float(segment_result["_init_cash"]) - 1.0)
        # A single-market benchmark keeps holding across adjacent windows,
        # so its boundary day earns the move from the previous window's last date.
        benchmark_first_return = None
        price_series = segment_result.get("_benchmark_price_series")
        if (price_series is not None and stitched_benchmark_segments
                and previous_segment_end == pd.Timestamp(segment["deploy_start"])):
            prior = price_series.loc[:stitched_benchmark_segments[-1].index[-1]]
            first_date = benchmark_segment.index[0]
            if not prior.empty and first_date in price_series.index:
                benchmark_first_return = float(price_series.loc[first_date]) / float(prior.iloc[-1]) - 1.0
        benchmark_first_returns.append(benchmark_first_return)
        stitched_equity_segments.append(equity_segment)
        stitched_benchmark_segments.append(benchmark_segment)
        previous_segment_end = pd.Timestamp(segment["deploy_end"])

    if not (stitched_equity_segments and stitched_benchmark_segments):
        return
    init_cash = float(benchmark_payload.get("init_cash", 1_000_000.0))
    benchmark_market = str(benchmark_payload.get("benchmark_market", "KRW-BTC")).upper()
    benchmark_mode = str(benchmark_payload.get("benchmark_mode", "single_market"))
    benchmark_label = {
        "portfolio_group": "PORTFOLIO_GROUP",
        "portfolio_group_rebalance": "PORTFOLIO_GROUP_REBALANCE",
    }.get(benchmark_mode, benchmark_market)
    periods_per_year = resolve_periods_per_year(
        infer_timeframe(evaluator.candle_dir, benchmark_payload.get("timeframe")),
        benchmark_payload.get("periods_per_year"),
    )
    stitched_equity_curve = _stitch_curves(
        stitched_equity_segments,
        init_cash=init_cash,
        name="stitched_oos_equity",
        first_returns=equity_first_returns,
    )
    stitched_benchmark_curve = _stitch_curves(
        stitched_benchmark_segments,
        init_cash=init_cash,
        name="stitched_oos_benchmark",
        first_returns=benchmark_first_returns,
    )
    stitched_summary = _build_stitched_summary(
        stitched_equity_curve,
        stitched_benchmark_curve,
        init_cash=init_cash,
        benchmark_label=benchmark_label,
        benchmark_mode=benchmark_mode,
        periods_per_year=periods_per_year,
        segment_count=len(stitched_equity_segments),
        risk_free_rate=benchmark_payload.get("risk_free_rate"),
    )
    stitched_equity_curve.to_frame(name="value").to_csv(
        out_dir / "stitched_oos_equity_curve.csv",
        encoding="utf-8-sig",
    )
    stitched_benchmark_curve.to_frame(name="value").to_csv(
        out_dir / "stitched_oos_benchmark_curve.csv",
        encoding="utf-8-sig",
    )
    stitched_summary.to_frame(name="value").to_csv(
        out_dir / "stitched_oos_summary.csv",
        encoding="utf-8-sig",
    )


def main() -> None:
    args = build_parser().parse_args()
    config = json.loads(Path(args.grid_config_json).read_text(encoding="utf-8-sig"))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    candle_dir_value = config.get("candle_dir") or config.get("daily_dir")
    if not candle_dir_value:
        raise SystemExit("config must define candle_dir or daily_dir")
    candle_dir = Path(str(candle_dir_value))
    source_cache_dir = _resolve_source_cache_dir(config, candle_dir, Path(config.get("out_dir", out_dir)))
    combinations = [combo for combo in _grid_combinations(config.get("grid", {}))
                    if _passes_constraints(combo, config.get("constraints", []))]
    if not combinations:
        raise SystemExit("No valid grid combinations after applying constraints")
    names = [config["run_name_template"].format(**combo) for combo in combinations]
    if len(set(names)) != len(names):
        raise SystemExit("run_name_template must give every combination its own name")
    preselection_plans = _prepare_grid_preselection(config, source_cache_dir, out_dir, combinations)
    combo_keys = sorted({key for combo in combinations for key in combo})

    first_context = {**combinations[0], "run_name": config["run_name_template"].format(**combinations[0])}
    first_backtest = _render_backtest_payload(config, first_context)
    allowed_markets = _render_value(config["universe_spec_template"], first_context).get("allowed_markets", [])
    primary_market = str(
        allowed_markets[0] if allowed_markets else first_backtest.get("benchmark_market", "KRW-BTC")).upper()
    folds = _build_folds(
        _evaluation_timestamps(config, combinations, candle_dir, source_cache_dir, primary_market,
                               preselected=preselection_plans is not None),
        is_months=args.is_months,
        oos_months=args.oos_months,
        step_months=args.step_months,
        window_mode=args.window_mode,
    )
    if not folds:
        raise SystemExit("No valid folds for requested walk-forward window")

    evaluator = _CandidateEvaluator(
        config, combinations, candle_dir, source_cache_dir, preselection_plans, args.candidate_feature_cache_mb)
    rows_by_fold = _evaluate_folds(evaluator, combinations, folds, primary_market)
    candidates = pd.DataFrame([row for rows in rows_by_fold for row in rows])
    winners = pd.DataFrame(_fold_winners(rows_by_fold, args.ranking_metric, primary_market, combo_keys))

    def write(name: str, frame: pd.DataFrame) -> None:
        frame.to_csv(out_dir / f"{name}.csv", index=False, encoding="utf-8-sig")

    # The fold rows show why windows failed, so they are saved before anything is summarized.
    write("fold_candidate_results", candidates)
    write("fold_winners", winners)
    write("candidate_summary", _summarize_candidates(candidates, winners, args.ranking_metric))
    write("walkforward_summary", _summarize_winners(winners, args.ranking_metric))
    if not winners.empty:
        _write_stitched_oos(evaluator, winners, first_backtest, out_dir)
    print(f"Wrote walk-forward results to {out_dir}")


if __name__ == "__main__":
    limit_research_memory()
    main()
