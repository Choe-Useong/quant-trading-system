#!/usr/bin/env python3
"""Analyze continuous v2 features with correlations, OLS and a time holdout.

This is a predictive research study, not a portfolio or execution simulator. Inference uses a
paired non-overlapping time-block bootstrap, including the final partial block.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib.features_v2 import SUPPORTED_SOURCE_COLUMNS, build_feature_frames_from_cache
from lib.feature_graph_v2 import required_source_columns_for_feature_specs
from lib.holdout_guard import refuse_holdout_rows
from lib.spec_io import load_feature_specs, load_feature_specs_from_payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-cache-dir", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--market-columns", default="", help="Comma-separated markets; default: all")
    parser.add_argument("--feature-spec-json", default="", help="Optional causal v2 feature-spec list")
    parser.add_argument("--features", default="", help="Resolved feature names; default: all built-in market states or all custom specs")
    parser.add_argument("--lookback-windows", default="", help="Trailing bar counts >= 2, e.g. 3,12,48,288; default: approximately 15min,1h,4h,24h")
    parser.add_argument("--forward-horizons", default="", help="Bars, e.g. 3,12,48; default: approximately 15min,1h,4h")
    parser.add_argument("--holdout-fraction", type=float, default=0.3)
    parser.add_argument("--split-date", default="", help="Optional first holdout signal timestamp (UTC), overrides fraction")
    parser.add_argument("--block-bars", type=int, default=0, help="0 = max(24-hour bars, 2 * longest horizon, 2 * longest built-in lookback)")
    parser.add_argument("--bootstrap-reps", type=int, default=4999)
    parser.add_argument("--min-count", type=int, default=100)
    parser.add_argument("--min-blocks", type=int, default=20)
    parser.add_argument("--seed", type=int, default=20261030)
    return parser


def csv_items(value: str) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))


def validate_causal_specs(specs) -> None:
    # Conservatively exclude fitted/global/calendar transforms from this study.
    # A successful graph evaluation alone does not establish causal timing.
    allowed = {"abs", "log", "true_range", "clip", "rolling_mean", "rolling_sum",
               "rolling_std", "rolling_max", "rolling_percentile", "rolling_zscore",
               "downside_vol", "rolling_drawdown_min", "efficiency_ratio", "momentum",
               "simple_return", "shift", "delta", "ewma", "wma",
               "subtract_reference", "ratio_to_reference", "elementwise_min", "elementwise_max"}
    for spec in specs:
        for step in spec.steps:
            if step.kind not in allowed:
                raise ValueError(f"Transform not reviewed for this causal event study: {step.kind}")
            if float(step.params.get("periods", 1)) < 0:
                raise ValueError("Future-looking negative periods are forbidden")
            if "window" in step.params and float(step.params["window"]) <= 0:
                raise ValueError("Trailing feature windows must be positive")


def validate_time_index(index: pd.Index) -> tuple[pd.DatetimeIndex, pd.Timedelta]:
    index = pd.DatetimeIndex(pd.to_datetime(index, utc=True))
    if len(index) < 3 or index.hasnans or index.has_duplicates or not index.is_monotonic_increasing:
        raise ValueError("Cache timestamps must be nonempty, unique and ordered")
    differences = np.diff(index.asi8)
    if differences[0] <= 0 or not np.all(differences == differences[0]):
        raise ValueError("A regular bar grid is required; missing bars are not filled or compressed")
    return index, pd.Timedelta(int(differences[0]), unit="ns")


def default_spec_payload(windows: list[int]) -> list[dict]:
    """Use trailing price changes, return dispersion and relative volume; no MA regime."""
    if not windows or any(window < 2 for window in windows):
        raise ValueError("Lookback windows must contain bar counts >= 2")
    payload = [{"source": "trade_price", "steps": [{"kind": "simple_return", "params": {"window": 1}}],
                "column_name": "ts_bar_return"}]
    for window in windows:
        payload.extend([
            {"source": "trade_price", "steps": [{"kind": "simple_return", "params": {"window": window}}],
             "column_name": f"past_return_{window}"},
            {"source": "ts_bar_return", "steps": [{"kind": "rolling_std", "params": {"window": window}}],
             "column_name": f"realized_vol_{window}"},
            {"source": "candle_acc_trade_volume", "steps": [{"kind": "shift", "params": {"periods": 1}},
                                                            {"kind": "rolling_mean", "params": {"window": window}}],
             "column_name": f"ts_volume_mean_{window}"},
            {"source": "candle_acc_trade_volume", "steps": [{"kind": "ratio_to_reference", "params": {"reference": f"ts_volume_mean_{window}"}}],
             "column_name": f"relative_volume_{window}"}])
    return payload


def default_feature_info(windows: list[int], interval: pd.Timedelta) -> dict[str, dict]:
    definitions = {"past_return": "close[t] / close[t-window] - 1",
                   "realized_vol": "population standard deviation of the last window one-bar simple returns; not annualized",
                   "relative_volume": "volume[t] / mean(volume[t-window:t-1]); current bar excluded from denominator"}
    return {f"{family}_{window}": {"feature_family": family, "lookback_bars": window,
                                   "lookback_time": str(interval * window), "definition": definition}
            for window in windows for family, definition in definitions.items()}


def forward_open_return(opening: pd.Series, horizon: int) -> pd.Series:
    """Features at close t; enter open t+1, exit open t+1+horizon."""
    if horizon < 1:
        raise ValueError("Horizon must be positive")
    return opening.shift(-(horizon + 1)).div(opening.shift(-1)).sub(1.0)


def split_masks(length: int, split: int, max_horizon: int) -> dict[str, np.ndarray]:
    positions = np.arange(length)
    # Every discovery exit must occur strictly before the first holdout bar.
    return {"discovery": positions + 1 + max_horizon < split, "holdout": positions >= split}


def fit_discovery_model(x: np.ndarray, y: np.ndarray, discovery: np.ndarray) -> dict:
    """Fit a separate intercept + slope per feature, using discovery rows only."""
    valid = discovery & np.isfinite(x) & np.isfinite(y)
    x_fit, y_fit = x[valid], y[valid]
    model = {"count": int(valid.sum()), "x_mean": np.nan, "x_std": np.nan,
             "intercept": np.nan, "slope": np.nan, "status": "insufficient_discovery"}
    if len(x_fit) < 3:
        return model
    mean, std = float(x_fit.mean()), float(x_fit.std())
    model.update(x_mean=mean, x_std=std)
    if not np.isfinite(std) or std <= 0:
        model["status"] = "constant_discovery_feature"
        return model
    z = (x_fit - mean) / std
    # Centered products avoid cancellation and use discovery's population SD.
    slope = float(np.mean(z * (y_fit - y_fit.mean())))
    model.update(intercept=float(y_fit.mean()), slope=slope, status="ok")
    return model


def by_adjust(pvalues: np.ndarray) -> np.ndarray:
    """Benjamini-Yekutieli FDR adjustment across the entire planned family.

    Untestable hypotheses count in the family as p=1; their output remains NaN.
    """
    values = np.asarray(pvalues, dtype=float)
    if not len(values):
        return values.copy()
    valid = np.isfinite(values)
    filled = np.where(valid, values, 1.0)
    order = np.argsort(filled)
    count = len(values)
    factor = count * np.sum(1.0 / np.arange(1, count + 1)) / np.arange(1, count + 1)
    adjusted = np.minimum.accumulate((filled[order] * factor)[::-1])[::-1].clip(0, 1)
    result = np.empty(count)
    result[order] = adjusted
    result[~valid] = np.nan
    return result


def statistics_from_sums(sums: np.ndarray) -> np.ndarray:
    """Columns: count, z, y, z*z, z*y, y*y, baseline SSE, frozen-model SSE.

    Return local OLS slope, Pearson correlation, frozen MSE gain and OOS R2.
    Local slopes describe each period; they are never used to update forecasts.
    """
    n, sx, sy, sxx, sxy, syy, base_sse, model_sse = np.moveaxis(sums, -1, 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        xx, yy, xy = sxx - sx * sx / n, syy - sy * sy / n, sxy - sx * sy / n
        valid_x = (n >= 3) & (xx > np.finfo(float).eps * np.maximum(1.0, np.abs(sxx)))
        valid_y = (n >= 3) & (yy > np.finfo(float).eps * np.maximum(1.0, np.abs(syy)))
        slope = np.where(valid_x, xy / xx, np.nan)
        pearson = np.where(valid_x & valid_y, xy / np.sqrt(xx * yy), np.nan).clip(-1, 1)
        gain = np.where(n > 0, (base_sse - model_sse) / n, np.nan)
        r2 = np.where(base_sse > 0, 1 - model_sse / base_sse, np.nan)
    return np.stack([slope, pearson, gain, r2], axis=-1)


def block_sufficient_stats(features: pd.DataFrame, returns: np.ndarray, models: dict,
                           phase_mask: np.ndarray, block_bars: int) -> np.ndarray:
    starts = np.arange(0, int(phase_mask.sum()), block_bars)
    if not len(starts):
        raise ValueError("Empty analysis period")
    y = returns[phase_mask]
    columns = []
    for name in features:
        model = models[name]
        if model["status"] != "ok":
            columns.extend([np.zeros(len(starts)) for _ in range(8)])
            continue
        x = features[name].to_numpy(float)[phase_mask]
        valid = np.isfinite(x) & np.isfinite(y)
        z = np.where(valid, (x - model["x_mean"]) / model["x_std"], 0.0)
        values = np.where(valid, y, 0.0)
        forecast = model["intercept"] + model["slope"] * z
        base_errors = np.where(valid, (values - model["intercept"]) ** 2, 0.0)
        model_errors = np.where(valid, (values - forecast) ** 2, 0.0)
        for vector in (valid.astype(float), z, values, z * z, z * values, values * values, base_errors, model_errors):
            columns.append(np.add.reduceat(vector, starts))
    return np.column_stack(columns).reshape(len(starts), len(features.columns), 8)


def paired_block_bootstrap(block_stats: np.ndarray, reps: int, seed: int) -> np.ndarray:
    """Pair feature/label blocks and frozen forecast errors, bounded-memory batches."""
    block_count, feature_count, _ = block_stats.shape
    rng = np.random.default_rng(seed)
    result = np.full((reps, feature_count, 4), np.nan)
    flat = block_stats.reshape(block_count, -1)
    probabilities = np.full(block_count, 1.0 / block_count)
    for start in range(0, reps, 256):
        size = min(256, reps - start)
        weights = rng.multinomial(block_count, probabilities, size=size).astype(float)
        sampled = (weights @ flat).reshape(size, feature_count, 8)
        result[start:start + size] = statistics_from_sums(sampled)
    return result


def bootstrap_inference(samples: np.ndarray, effect: float, alternative: str = "two-sided") -> tuple[float, float, float]:
    valid = samples[np.isfinite(samples)]
    if len(valid) < math.ceil(len(samples) * 0.99):
        return np.nan, np.nan, np.nan
    lower, upper = np.quantile(valid, [0.025, 0.975])
    # Center the paired bootstrap distribution at zero for a two-sided null test.
    if alternative == "two-sided":
        tail = np.count_nonzero(np.abs(valid - effect) >= abs(effect))
    elif alternative == "greater":
        tail = np.count_nonzero(valid - effect >= effect)
    else:
        raise ValueError("Unsupported alternative")
    pvalue = (tail + 1.0) / (len(valid) + 1.0)
    return float(lower), float(upper), float(pvalue)


def describe(x: np.ndarray, y: np.ndarray, model: dict) -> dict:
    valid = np.isfinite(x) & np.isfinite(y)
    x, y = x[valid], y[valid]
    row = {"count": len(x), "mean_return_pct": float(np.mean(y) * 100) if len(y) else np.nan,
           "pearson": np.nan, "spearman": np.nan, "local_slope_pct_per_discovery_sd": np.nan,
           "frozen_slope_pct_per_discovery_sd": model["slope"] * 100,
           "frozen_intercept_pct": model["intercept"] * 100,
           "baseline_mse_bps2": np.nan, "model_mse_bps2": np.nan,
           "mse_gain_bps2": np.nan, "r2_vs_discovery_mean": np.nan}
    if model["status"] != "ok" or not len(x):
        return row
    z = (x - model["x_mean"]) / model["x_std"]
    forecast = model["intercept"] + model["slope"] * z
    base_sse = np.sum((y - model["intercept"]) ** 2)
    model_sse = np.sum((y - forecast) ** 2)
    sums = np.array([len(x), z.sum(), y.sum(), z @ z, z @ y, y @ y, base_sse, model_sse])
    slope, pearson, gain, r2 = statistics_from_sums(sums)
    # Spearman is descriptive only: fixed-rank block sums are not an exact
    # Spearman bootstrap, so do not manufacture a significance test for it.
    if len(x) >= 3 and np.std(x) > 0 and np.std(y) > 0:
        row["spearman"] = float(pd.Series(x).rank().corr(pd.Series(y).rank()))
    row.update(pearson=float(pearson), local_slope_pct_per_discovery_sd=float(slope * 100),
               baseline_mse_bps2=float(base_sse / len(x) * 1e8), model_mse_bps2=float(model_sse / len(x) * 1e8),
               mse_gain_bps2=float(gain * 1e8), r2_vs_discovery_mean=float(r2))
    return row


def analyze_period(features: pd.DataFrame, returns: np.ndarray, models: dict, phase_mask: np.ndarray,
                   *, block_bars: int, reps: int, seed: int, min_count: int, min_blocks: int,
                   test_forecasts: bool) -> list[dict]:
    blocks = block_sufficient_stats(features, returns, models, phase_mask, block_bars)
    samples = paired_block_bootstrap(blocks, reps, seed)
    rows = []
    for idx, name in enumerate(features):
        model = models[name]
        row = describe(features[name].to_numpy(float)[phase_mask], returns[phase_mask], model)
        active_blocks = int(np.count_nonzero(blocks[:, idx, 0]))
        status = model["status"]
        if status == "ok" and row["count"] < min_count:
            status = "insufficient_observations"
        elif status == "ok" and active_blocks < min_blocks:
            status = "insufficient_time_blocks"
        if status == "ok" and not np.isfinite(row["local_slope_pct_per_discovery_sd"]):
            status = "constant_period_feature"
        row.update(feature=name, active_blocks=active_blocks, status=status)
        for metric, column, sample_idx, scale, enabled, alternative in (
                ("slope", "local_slope_pct_per_discovery_sd", 0, 100, True, "two-sided"),
                ("mse_gain", "mse_gain_bps2", 2, 1e8, test_forecasts, "greater")):
            lower, upper, pvalue = (bootstrap_inference(samples[:, idx, sample_idx], row[column] / scale, alternative)
                                     if status == "ok" and enabled else (np.nan,) * 3)
            row.update({f"{metric}_ci_low": lower * scale, f"{metric}_ci_high": upper * scale,
                        f"{metric}_pvalue": pvalue})
            if status == "ok" and enabled and not np.isfinite(pvalue):
                row["status"] = "unstable_bootstrap"
        rows.append(row)
    return rows


def adjust_families(summary: pd.DataFrame) -> pd.DataFrame:
    summary = summary.copy()
    summary["slope_qvalue_by"] = np.nan
    summary["mse_gain_qvalue_by"] = np.nan
    for phase in summary["phase"].unique():
        mask = summary["phase"].eq(phase)
        metrics = ["slope"] + (["mse_gain"] if phase == "holdout" else [])
        adjusted = by_adjust(summary.loc[mask, [f"{metric}_pvalue" for metric in metrics]].to_numpy().ravel()).reshape(-1, len(metrics))
        summary.loc[mask, [f"{metric}_qvalue_by" for metric in metrics]] = adjusted
    return summary


def make_report(summary: pd.DataFrame, metadata: dict) -> str:
    keys = ["market", "feature", "horizon_bars"]
    paired = summary[summary.phase.eq("holdout")].merge(summary[summary.phase.eq("discovery")], on=keys, suffixes=("", "_discovery"))
    consistent = paired[(paired.status == "ok") & (paired.status_discovery == "ok") &
                        (paired.slope_qvalue_by_discovery < 0.05) & (paired.slope_qvalue_by < 0.05) &
                        (paired.local_slope_pct_per_discovery_sd * paired.local_slope_pct_per_discovery_sd_discovery > 0)]
    predictive = consistent[(consistent.mse_gain_bps2 > 0) & (consistent.mse_gain_qvalue_by < 0.05)]
    lines = ["# Continuous time-series feature analysis v2", "", f"- Signals split at: {metadata['split_timestamp_utc']}",
             f"- Analysis mode: {metadata['analysis_mode']}; lookback windows (bars): {metadata['lookback_windows']}",
             f"- Block length: {metadata['block_bars']} bars; bootstrap replications: {metadata['bootstrap_reps']}",
             "- Labels: next-bar open to open after the stated number of bars.",
             "- Continuous features: no buckets, thresholds, regime split or entry-rule optimization.",
             "- Separate univariate OLS for each feature; relationships do not control for the other features.",
             "- Feature mean/SD and forecast coefficients are fitted in discovery and frozen for holdout.",
             "- Local slopes describe each period; holdout local slopes never update forecast coefficients.",
             "- Pearson and Spearman correlations are descriptive. Only OLS slope and holdout MSE improvement are tested.",
             "- Slope tests are two-sided; holdout MSE-gain tests are one-sided (improvement > 0).",
             "- BY correction covers all markets/features/horizons, separately by phase; holdout combines both test metrics.",
             "- Confidence intervals are pointwise 95%, not simultaneous intervals.",
             "- OOS R2 compares the frozen forecast against discovery's mean-return forecast on the same holdout rows.",
             "- MSE inference conditions on the fitted discovery model; it does not refit the model in bootstrap samples.",
             "- Funding, fees, leverage, fills and liquidation are not simulated; this output is not trading PnL.",
             "- Counts include overlapping observations; time blocks are resampled jointly for features, labels and forecast errors.",
             "- Block bootstrap assumes sufficiently stable, weakly dependent data; rerun with different block lengths.",
             "- Lookback windows are predeclared measurement scales, not optimized parameters; no moving-average price rule is used by default.",
             "- A chronological holdout is not untouched if these historical data have already informed research.", "",
             f"Same-direction slopes passing BY q < 0.05 in both periods: {len(consistent)}",
             f"Of these, frozen forecasts also improve holdout MSE at BY q < 0.05: {len(predictive)}", ""]
    if len(consistent):
        lines += ["| Market | Feature | Horizon bars | Holdout slope (pp / discovery SD) | Slope BY q | OOS R2 | MSE gain BY q |",
                  "|---|---|---:|---:|---:|---:|---:|"]
        for row in consistent.sort_values("slope_qvalue_by").head(20).itertuples():
            lines.append(f"| {row.market} | {row.feature} | {row.horizon_bars} | {row.local_slope_pct_per_discovery_sd:.5f} | {row.slope_qvalue_by:.4g} | {row.r2_vs_discovery_mean:.5g} | {row.mse_gain_qvalue_by:.4g} |")
    else:
        lines.append("No feature passed the same-direction slope screening rule. This does not rule out nonlinear relationships.")
    lines += ["", "See summary.csv for correlations, slopes, forecast errors and sample-size flags;",
              "yearly_summary.csv for descriptive period stability; metadata.json for frozen models and source hashes.", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not 0 < args.holdout_fraction < 1 or args.bootstrap_reps < 199:
        raise ValueError("Require 0 < holdout-fraction < 1 and bootstrap-reps >= 199")
    if args.min_count < 3 or args.min_blocks < 2 or args.block_bars < 0 or args.seed < 0:
        raise ValueError("Invalid count, block or seed setting")
    cache = Path(args.source_cache_dir)
    opening = pd.read_parquet(cache / "opening_price.parquet")
    raw_index = opening.index
    index, interval = validate_time_index(raw_index)
    markets = csv_items(args.market_columns) or list(opening.columns)
    if any(market not in opening.columns for market in markets):
        raise ValueError("Requested market is absent from opening_price.parquet")
    opening = opening.loc[:, markets]
    refuse_holdout_rows(raw_index, markets)
    if not np.all(np.isfinite(opening.to_numpy(float)) & (opening.to_numpy(float) > 0)):
        raise ValueError("Opening prices must be finite and positive; missing bars are not filled")
    opening.index = index
    def bars(duration):
        return max(1, math.ceil(pd.Timedelta(duration) / interval))

    if args.feature_spec_json and args.lookback_windows:
        raise ValueError("lookback-windows only configures built-in features; set custom feature windows in the feature spec")
    if args.feature_spec_json:
        windows = []
    elif args.lookback_windows:
        windows = sorted(set(map(int, csv_items(args.lookback_windows))))
    else:
        windows = sorted({max(2, bars(duration)) for duration in ("15min", "1h", "4h", "24h")})
    if not args.feature_spec_json and (not windows or min(windows) < 2):
        raise ValueError("Lookback windows must be bar counts >= 2")
    horizons = sorted(set(map(int, csv_items(args.forward_horizons)))) if args.forward_horizons else sorted({bars("15min"), bars("1h"), bars("4h")})
    if not horizons or min(horizons) < 1:
        raise ValueError("Forward horizons must be positive bar counts")
    block_bars = args.block_bars or max(bars("24h"), 2 * max(horizons), 2 * max(windows, default=0))
    if block_bars <= max(horizons):
        raise ValueError("Block length must exceed the longest overlapping return horizon")
    split = int(index.searchsorted(pd.Timestamp(args.split_date).tz_localize("UTC") if pd.Timestamp(args.split_date).tzinfo is None
                                  else pd.Timestamp(args.split_date).tz_convert("UTC"))) if args.split_date else int(len(index) * (1 - args.holdout_fraction))
    if not max(horizons) + 2 < split < len(index) - max(horizons) - 2:
        raise ValueError("Split must leave discovery and holdout observations with complete future labels")
    phases = split_masks(len(index), split, max(horizons))
    payload = default_spec_payload(windows) if not args.feature_spec_json else []
    feature_info = default_feature_info(windows, interval)
    specs = load_feature_specs(Path(args.feature_spec_json)) if args.feature_spec_json else load_feature_specs_from_payload(payload)
    validate_causal_specs(specs)
    names = csv_items(args.features) or ([spec.resolved_column_name() for spec in specs] if args.feature_spec_json else list(feature_info))
    required, uses_market_source = required_source_columns_for_feature_specs(specs, SUPPORTED_SOURCE_COLUMNS)
    if uses_market_source:
        raise ValueError("Cross-market source specs are outside this per-market study; use per-market causal features")
    sources, source_hashes = {}, {}
    for name in sorted(required):
        path = cache / f"{name}.parquet"
        frame = pd.read_parquet(path)
        source_index = pd.DatetimeIndex(pd.to_datetime(frame.index, utc=True))
        if not source_index.equals(index) or any(market not in frame.columns for market in markets):
            raise ValueError(f"Source cache axes differ from opening prices: {name}")
        frame = frame.loc[:, markets]
        frame.index = index
        if not np.isfinite(frame.to_numpy(float)).all():
            raise ValueError(f"Source contains missing or nonfinite values: {name}")
        if name == "trade_price" and (frame.to_numpy(float) <= 0).any():
            raise ValueError("Trade prices must be positive")
        sources[name] = frame
        source_hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    source_hashes["opening_price"] = hashlib.sha256((cache / "opening_price.parquet").read_bytes()).hexdigest()
    resolved = build_feature_frames_from_cache(cache, specs, market_columns=markets, output_market_columns=markets, source_frames=sources)
    if not names or any(name not in resolved for name in names):
        raise ValueError("Selected features must resolve from the v2 feature specs")
    summary_rows, yearly_rows, frozen = [], [], {}
    for market in markets:
        features = pd.DataFrame({name: resolved[name][market] for name in names}, index=index)
        frozen[market] = {}
        for horizon in horizons:
            returns = forward_open_return(opening[market], horizon).to_numpy(float)
            models = {name: fit_discovery_model(features[name].to_numpy(float), returns, phases["discovery"]) for name in names}
            for model in models.values():
                if model["count"] < args.min_count:
                    model["status"] = "insufficient_discovery"
            frozen[market][str(horizon)] = models
            for phase_idx, (phase, mask) in enumerate(phases.items()):
                print(f"{market}: horizon={horizon} bars, {phase}, continuous_features={len(names)}", flush=True)
                rows = analyze_period(features, returns, models, mask, block_bars=block_bars, reps=args.bootstrap_reps,
                                      seed=args.seed + phase_idx, min_count=args.min_count,
                                      min_blocks=args.min_blocks, test_forecasts=phase == "holdout")
                for row in rows:
                    row.update(market=market, phase=phase, horizon_bars=horizon, horizon_time=str(interval * horizon))
                    row.update({key: value for key, value in feature_info.get(row['feature'], {}).items() if key != 'definition'})
                summary_rows.extend(rows)
                for year in sorted(set(index[mask].year)):
                    year_mask = mask & (index.year == year)
                    for name in names:
                        row = describe(features[name].to_numpy(float)[year_mask], returns[year_mask], models[name])
                        row.update(market=market, phase=phase, year=int(year), feature=name, horizon_bars=horizon)
                        row.update({key: value for key, value in feature_info.get(name, {}).items() if key != 'definition'})
                        yearly_rows.append(row)
    summary = adjust_families(pd.DataFrame(summary_rows))
    metadata = {"schema_version": 2, "analysis_mode": "continuous",
                "feature_mode": "custom" if args.feature_spec_json else "market_state",
                "lookback_windows": windows, "feature_definitions": feature_info,
                "arguments": vars(args), "source_cache_dir": str(cache.resolve()),
                "source_sha256": source_hashes, "bar_interval": str(interval), "markets": markets,
                "start_utc": index[0].isoformat(), "end_utc": index[-1].isoformat(),
                "split_timestamp_utc": index[split].isoformat(), "split_position": split,
                "discovery_last_signal_utc": index[np.flatnonzero(phases['discovery'])[-1]].isoformat(),
                "purged_signal_bars": max(horizons) + 1, "forward_horizons": horizons,
                "feature_specs": json.loads(Path(args.feature_spec_json).read_text(encoding="utf-8-sig")) if args.feature_spec_json else payload,
                "analyzed_features": names, "discovery_models": frozen,
                "model": "separate univariate OLS with intercept; discovery-only mean/SD scaling and frozen holdout forecasts",
                "block_bars": block_bars, "bootstrap_reps": args.bootstrap_reps,
                "bootstrap_method": "paired_nonoverlapping_time_blocks_with_partial_final_block",
                "pvalue_method": "centered_bootstrap_plus_one; slope two-sided, holdout MSE gain one-sided greater",
                "ci_method": "pointwise_percentile_95", "spearman_inference": "descriptive only; no naive IID p-value or fixed-rank bootstrap",
                "fdr_method": "BY", "family_scope": "all markets x features x horizons, separately by phase; slope only in discovery, slope and MSE gain in holdout",
                "hypotheses_per_phase": {phase: int(count) * (2 if phase == "holdout" else 1) for phase, count in summary.groupby("phase").size().items()},
                "minimum_bootstrap_pvalue": 1 / (args.bootstrap_reps + 1),
                "feature_causality": "Trailing transform allowlist; global fitted/calendar transforms and cross-market sources rejected",
                "forecast_baseline": "discovery mean return on the same per-feature valid rows",
                "forecast_inference": "conditional on discovery fit; coefficients are not refitted on holdout or bootstrap samples",
                "execution_model": "none; no fees, funding, leverage or trade win-rate calculation",
                "overlapping_events": True, "naive_cache_timezone_assumed": "UTC" if pd.DatetimeIndex(raw_index).tz is None else None,
                "created_utc": pd.Timestamp.now(tz="UTC").isoformat()}
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    summary.to_csv(out / "summary.csv", index=False)
    pd.DataFrame(yearly_rows).to_csv(out / "yearly_summary.csv", index=False)
    def finite_json(value):
        if isinstance(value, dict):
            return {key: finite_json(item) for key, item in value.items()}
        if isinstance(value, list):
            return [finite_json(item) for item in value]
        return None if isinstance(value, float) and not np.isfinite(value) else value

    (out / "metadata.json").write_text(json.dumps(finite_json(metadata), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    (out / "report.md").write_text(make_report(summary, metadata), encoding="utf-8")
    print(f"Saved {len(summary)} rows to {out}; see report.md", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
