#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np
import pandas as pd
from arch.bootstrap import StationaryBootstrap, optimal_block_length


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib.backtest_engine_v2 import read_backtest_curve, resolve_backtest_artifact
from lib.holdout_guard import refuse_holdout_rows
from lib.performance_v2 import anchor_initial_cash

DAILY_BLOCK = 28  # mean block length in days when --strategy is used with --block-size auto
MIN_BLOCKS = 10  # fewer blocks make luck look much smaller than it is
FEW_BLOCKS = 30


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Estimate uncertainty for selected v2 backtest candidates using paired "
            "stationary block bootstrap."
        )
    )
    parser.add_argument(
        "--backtest-dir",
        action="append",
        help=(
            "Candidate backtest directory containing equity_curve/benchmark_curve in CSV or Parquet, "
            "and summary.csv. Repeat for multiple candidates."
        ),
    )
    parser.add_argument(
        "--bootstrap-reps",
        type=int,
        help="Number of stationary bootstrap replications (default 1000; 5000 with --strategy)",
    )
    parser.add_argument(
        "--block-size",
        default="auto",
        help="Positive integer or 'auto' to use the median optimal stationary block length (28 days with --strategy)",
    )
    parser.add_argument("--random-seed", type=int, default=42, help="Random seed")
    parser.add_argument("--start-date", help="Optional inclusive analysis start date")
    parser.add_argument("--end-date", help="Optional inclusive analysis end date")
    parser.add_argument(
        "--n-trials",
        type=float,
        help=(
            "Number of trials behind the selection. Adds per-period deflated Sharpe columns "
            "(variance of trial Sharpes taken as 1/T)."
        ),
    )
    parser.add_argument(
        "--out-dir",
        help=(
            "Output directory. By default uses data/research/uncertainty/<grid_name>; "
            "all candidates must then belong to the same grid."
        ),
    )
    daily = parser.add_argument_group(
        "one strategy on daily returns",
        "Use --strategy instead of --backtest-dir, with --compare-to, --trials or both. A SOURCE is a backtest "
        "directory or a CSV/Parquet table of daily returns; pick one column with path#column.",
    )
    daily.add_argument("--strategy", metavar="SOURCE", help="The strategy to check")
    daily.add_argument("--compare-to", metavar="SOURCE",
                       help="Another strategy: differences and how much of them can be chance")
    daily.add_argument("--trials", metavar="SOURCE", action="append",
                       help="Everything tried before the strategy was chosen (all columns of a table, or a backtest "
                            "directory). Repeatable. Adds the Sharpe left after the luck of the best of them")
    daily.add_argument("--days-per-year", type=int,
                       help="Default: 365 when the returns include weekends, otherwise 252")
    daily.add_argument("--not-binance-alts", action="store_true",
                       help="The returns do not come from Binance altcoin futures, so the closed holdout period of "
                            "notes/holdout_registry.csv does not apply")
    return parser


def _resolve_path(value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT_DIR / path


def _read_curve(path: Path, label: str) -> pd.Series:
    path = resolve_backtest_artifact(path, prefer_summary=True)
    frame = read_backtest_curve(path)
    if frame.empty or frame.shape[1] != 1:
        raise ValueError(f"{label} curve must contain exactly one value column: {path}")
    curve = pd.to_numeric(frame.iloc[:, 0], errors="coerce").dropna().sort_index()
    if len(curve) < 3:
        raise ValueError(f"{label} curve needs at least 3 observations: {path}")
    if curve.index.has_duplicates:
        raise ValueError(f"{label} curve index contains duplicate timestamps: {path}")
    if (curve <= 0.0).any():
        raise ValueError(f"{label} curve must remain positive: {path}")
    curve.name = label
    return curve


def _read_summary(path: Path) -> pd.Series:
    if not path.exists():
        raise FileNotFoundError(f"Missing backtest summary: {path}")
    frame = pd.read_csv(path, index_col=0)
    if frame.empty or frame.shape[1] != 1:
        raise ValueError(f"Backtest summary must contain exactly one value column: {path}")
    return frame.iloc[:, 0]


def _safe_float(value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return float("nan")
    return result if math.isfinite(result) else float("nan")


def _annualization_factor(summary: pd.Series) -> int:
    value = _safe_float(summary.get("Periods Per Year"))
    if not math.isfinite(value) or value <= 0:
        raise ValueError("summary.csv must contain a positive 'Periods Per Year'")
    return int(round(value))


def _aligned_returns(
    backtest_dir: Path,
    *,
    start_date: pd.Timestamp | None = None,
    end_date: pd.Timestamp | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    strategy_curve = _read_curve(backtest_dir / "equity_curve.csv", "strategy")
    benchmark_curve = _read_curve(backtest_dir / "benchmark_curve.csv", "benchmark")
    aligned = pd.concat([strategy_curve, benchmark_curve], axis=1, join="inner").dropna()
    if start_date is not None:
        aligned = aligned.loc[aligned.index >= start_date]
    if end_date is not None:
        aligned = aligned.loc[aligned.index <= end_date]
    if len(aligned) < 3:
        raise ValueError(f"Strategy and benchmark have insufficient common observations: {backtest_dir}")
    boundary_tolerance = pd.Timedelta(days=7)
    if start_date is not None and aligned.index.min() > start_date + boundary_tolerance:
        raise ValueError(
            f"Common data starts at {aligned.index.min().date()}, later than requested {start_date.date()}: "
            f"{backtest_dir}"
        )
    if end_date is not None and aligned.index.max() < end_date - boundary_tolerance:
        raise ValueError(
            f"Common data ends at {aligned.index.max().date()}, earlier than requested {end_date.date()}: "
            f"{backtest_dir}"
        )
    returns = aligned.pct_change().dropna()
    if returns.empty or not np.isfinite(returns.to_numpy(dtype=float)).all():
        raise ValueError(f"Aligned returns contain invalid values: {backtest_dir}")
    if (returns <= -1.0).any(axis=None):
        raise ValueError(f"Returns at or below -100% cannot be compounded: {backtest_dir}")
    return returns, aligned


def _resolve_block_size(returns: pd.DataFrame, requested: str) -> tuple[int, float | None]:
    if requested.lower() != "auto":
        block_size = int(requested)
        if block_size <= 0:
            raise ValueError("block-size must be positive")
        return block_size, None

    block_table = optimal_block_length(returns)
    raw_values = pd.to_numeric(block_table["stationary"], errors="coerce").dropna()
    if raw_values.empty:
        return 1, None
    raw_median = float(raw_values.median())
    return max(1, int(round(raw_median))), raw_median


def _cagr_from_returns(returns: np.ndarray, annualization_factor: int) -> float:
    total_factor = float(np.prod(1.0 + returns))
    if total_factor <= 0.0:
        return float("nan")
    return float(total_factor ** (annualization_factor / len(returns)) - 1.0)


def _max_drawdown_loss_pct(returns: np.ndarray) -> float:
    curve = np.concatenate(([1.0], np.cumprod(1.0 + returns)))
    running_max = np.maximum.accumulate(curve)
    return float(-np.min((curve / running_max) - 1.0) * 100.0)


def _longest_drawdown_duration_bars(returns: np.ndarray) -> int:
    curve = np.concatenate(([1.0], np.cumprod(1.0 + returns)))
    peak = float(curve[0])
    current_duration = 0
    longest_duration = 0
    for value in curve[1:]:
        current_value = float(value)
        if current_value >= peak:
            if current_duration > 0:
                longest_duration = max(longest_duration, current_duration + 1)
            peak = current_value
            current_duration = 0
        else:
            current_duration += 1
            longest_duration = max(longest_duration, current_duration)
    return longest_duration


EULER_GAMMA = 0.5772156649015329


def expected_max_sharpe(n_trials: float, sr_var: float) -> float:
    """Bailey & Lopez de Prado expected maximum per-period Sharpe of n_trials null trials."""
    if n_trials <= 1:
        return 0.0
    normal = NormalDist()
    return math.sqrt(sr_var) * (
        (1.0 - EULER_GAMMA) * normal.inv_cdf(1.0 - 1.0 / n_trials)
        + EULER_GAMMA * normal.inv_cdf(1.0 - 1.0 / (n_trials * math.e))
    )


def deflated_sharpe_from_stats(
    sr: float, t: int, skew: float, kurt: float, n_trials: float, sr_var: float | None = None
) -> dict[str, float]:
    """Deflated Sharpe ratio from per-period moments; kurt is non-excess (normal = 3).

    sr_var is the variance of the trials' per-period Sharpe estimates; None uses 1/t.
    """
    if t < 2:
        raise ValueError("Deflated Sharpe needs at least 2 observations")
    variance = 1.0 / t if sr_var is None else float(sr_var)
    sr0 = expected_max_sharpe(n_trials, variance)
    scale = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr**2
    if not scale > 0:
        raise ValueError("Non-positive Sharpe standard error term")
    dsr = NormalDist().cdf((sr - sr0) * math.sqrt(t - 1) / math.sqrt(scale))
    return {"sr": sr, "sr0": sr0, "dsr": dsr, "t": int(t), "skew": skew, "kurt": kurt,
            "n_trials": float(n_trials), "sr_var": variance}


def deflated_sharpe(returns, n_trials: float, sr_var: float | None = None) -> dict[str, float]:
    """Deflated Sharpe ratio of one per-period return series (all moments per period)."""
    values = np.asarray(returns, dtype=float)
    values = values[np.isfinite(values)]
    if len(values) < 3:
        raise ValueError("Deflated Sharpe needs at least 3 finite returns")
    std = values.std(ddof=1)
    if not std > 0:
        raise ValueError("Deflated Sharpe needs non-constant returns")
    centered = values - values.mean()
    m2 = (centered**2).mean()
    skew = float((centered**3).mean() / m2**1.5)
    kurt = float((centered**4).mean() / m2**2)
    return deflated_sharpe_from_stats(float(values.mean() / std), len(values), skew, kurt, n_trials, sr_var)


def _observed_stats(aligned: pd.DataFrame, annualization_factor: int) -> dict[str, float]:
    strategy_returns = aligned["strategy"].pct_change().dropna().to_numpy(dtype=float)
    benchmark_returns = aligned["benchmark"].pct_change().dropna().to_numpy(dtype=float)
    strategy_cagr = _cagr_from_returns(strategy_returns, annualization_factor)
    benchmark_cagr = _cagr_from_returns(benchmark_returns, annualization_factor)
    return {
        "Observed Strategy CAGR [%]": strategy_cagr * 100.0,
        "Observed Benchmark CAGR [%]": benchmark_cagr * 100.0,
        "Observed Excess CAGR [pp]": (strategy_cagr - benchmark_cagr) * 100.0,
        "Observed Strategy MDD Loss [%]": _max_drawdown_loss_pct(strategy_returns),
        "Observed Strategy Longest Drawdown Duration Bars": float(
            _longest_drawdown_duration_bars(strategy_returns)
        ),
    }


def compute_bootstrap_uncertainty(
    returns: pd.DataFrame,
    *,
    annualization_factor: int,
    bootstrap_reps: int,
    block_size: int,
    random_seed: int,
) -> dict[str, float]:
    if bootstrap_reps <= 0:
        raise ValueError("bootstrap-reps must be positive")

    excess_cagrs = np.empty(bootstrap_reps, dtype=float)
    strategy_cagrs = np.empty(bootstrap_reps, dtype=float)
    mdd_losses = np.empty(bootstrap_reps, dtype=float)
    drawdown_durations = np.empty(bootstrap_reps, dtype=float)
    underperformed = np.empty(bootstrap_reps, dtype=bool)

    bootstrap = StationaryBootstrap(block_size, returns, seed=random_seed)
    for idx, (positional, _) in enumerate(bootstrap.bootstrap(bootstrap_reps)):
        sample = positional[0]
        sample_values = sample.to_numpy(dtype=float) if isinstance(sample, pd.DataFrame) else np.asarray(sample)
        strategy_sample = sample_values[:, 0]
        benchmark_sample = sample_values[:, 1]
        strategy_cagr = _cagr_from_returns(strategy_sample, annualization_factor)
        benchmark_cagr = _cagr_from_returns(benchmark_sample, annualization_factor)
        strategy_total_factor = float(np.prod(1.0 + strategy_sample))
        benchmark_total_factor = float(np.prod(1.0 + benchmark_sample))

        strategy_cagrs[idx] = strategy_cagr * 100.0
        excess_cagrs[idx] = (strategy_cagr - benchmark_cagr) * 100.0
        mdd_losses[idx] = _max_drawdown_loss_pct(strategy_sample)
        drawdown_durations[idx] = _longest_drawdown_duration_bars(strategy_sample)
        underperformed[idx] = strategy_total_factor < benchmark_total_factor

    return {
        "Bootstrap Strategy CAGR P05 [%]": float(np.quantile(strategy_cagrs, 0.05)),
        "Bootstrap Excess CAGR P05 [pp]": float(np.quantile(excess_cagrs, 0.05)),
        "Bootstrap Benchmark Underperformance Probability [%]": float(underperformed.mean() * 100.0),
        "Bootstrap MDD Loss P95 [%]": float(np.quantile(mdd_losses, 0.95)),
        "Bootstrap Drawdown Duration P95 Bars": float(np.quantile(drawdown_durations, 0.95)),
    }


def _daily_index(index: pd.Index, label: str) -> pd.DatetimeIndex:
    times = pd.DatetimeIndex(pd.to_datetime(index))
    if times.tz is not None:
        # bars dated at local midnight keep their date; intraday bars are grouped into UTC days
        daily = (times == times.normalize()).all()
        times = times.tz_localize(None) if daily else times.tz_convert("UTC").tz_localize(None)
    if times.hasnans or times.has_duplicates:
        raise ValueError(f"{label}: dates are missing or repeated")
    return times


def _require_daily(index: pd.DatetimeIndex, path: Path) -> None:
    if len(index) > 2 and np.median(np.diff(index.to_numpy()) / np.timedelta64(1, "D")) > 1:
        raise ValueError(f"{path} does not hold daily returns: its rows are usually more than a day apart")


def read_daily_source(source: str) -> tuple[pd.DataFrame, pd.Series | None]:
    """Daily returns (one column per strategy) and, for a backtest directory, its equity on the original bars.

    The equity starts with the starting cash, so the first day's entry costs count as a return.
    """
    location, _, column = str(source).partition("#")
    path = _resolve_path(location)
    if path.is_dir():
        if column:
            raise ValueError(f"path#column is for return tables, not backtest directories: {source}")
        path = path if path.name == "backtest" else path / "backtest"
        equity = _read_curve(path / "equity_curve.csv", "equity")
        equity.index = _daily_index(equity.index, source)
        cash = _safe_float(_read_summary(path / "summary.csv").get("Start Value"))
        if not cash > 0:
            raise ValueError(f"summary.csv must contain a positive 'Start Value': {path}")
        last = equity.resample("1D").last().dropna()
        _require_daily(last.index, path)
        daily = anchor_initial_cash(last, cash).pct_change().iloc[1:]
        return daily.to_frame(path.parent.name), anchor_initial_cash(equity, cash)
    table = read_backtest_curve(path)
    if column:
        if column not in table:
            raise ValueError(f"No column {column!r} in {path}; it has {list(map(str, table.columns))[:10]}")
        table = table[[column]]
    table = table.apply(pd.to_numeric).astype(float)
    table.index = _daily_index(table.index, source)
    if (table.index != table.index.normalize()).any():
        raise ValueError(f"{path} must hold one return per day; its dates carry a time of day")
    if (table <= -1.0).any(axis=None):
        raise ValueError(f"{path} holds returns at or below -100%; is it an equity curve instead of returns?")
    if table.abs().median().max() > 1.0:
        raise ValueError(f"{path} does not look like returns in fractions (0.01 = 1%)")
    table = table.sort_index()
    _require_daily(table.index, path)
    return table, None


def _one_strategy(table: pd.DataFrame, source: str, begin, end) -> pd.Series:
    if table.shape[1] != 1:
        raise ValueError(f"{source} has {table.shape[1]} columns; choose one with path#column")
    series = table.iloc[:, 0].loc[begin:end]
    series = series.loc[series.first_valid_index():series.last_valid_index()]
    if series.dropna().empty:
        raise ValueError(f"{source} has no returns in the requested period")
    if series.isna().any():
        raise ValueError(f"{source} has no return on {series.index[series.isna()][0].date()}, inside its period")
    return series


def _infer_days_per_year(index: pd.DatetimeIndex) -> int:
    """365 for a market open every day (then no day may be missing), otherwise 252."""
    if (index.dayofweek >= 5).mean() < 0.1:
        return 252
    gaps = np.flatnonzero(np.diff(index.to_numpy()) > np.timedelta64(1, "D"))
    if len(gaps):
        raise ValueError(f"Returns include weekends but {index[gaps[0]].date()} is not followed by the next day")
    return 365


def _require_days(table: pd.DataFrame, days: pd.DatetimeIndex) -> pd.DataFrame:
    """Never fill a missing day: a zero return would change that column's Sharpe and its luck."""
    out = table.reindex(days)
    bad = out.columns[out.isna().any()]
    if len(bad):
        first = out.index[out[bad[0]].isna()][0].date()
        raise ValueError(f"{len(bad)} column(s) lack days between {days[0].date()} and {days[-1].date()}, e.g. "
                         f"{bad[0]} on {first}; use --start-date/--end-date for the common period or drop them")
    return out


def _day_counts(n: int, reps: int, block_size: int, seed: int) -> np.ndarray:
    """How often each day is drawn in each stationary block bootstrap sample (reps x n)."""
    bootstrap = StationaryBootstrap(block_size, np.arange(n), seed=seed)
    return np.stack([np.bincount(sample[0][0], minlength=n) for sample in bootstrap.bootstrap(reps)]).astype(float)


def _resampled_sharpe(values: np.ndarray, counts: np.ndarray) -> np.ndarray:
    """Per-day Sharpe of every column (last axis) in every sample (first axis)."""
    n = len(values)
    mean = counts @ values / n
    variance = (counts @ values**2 / n - mean**2) * n / (n - 1)
    flat = variance <= 1e-12 * values.var(axis=0)  # a sample without a single trade
    return np.where(flat, 0.0, mean / np.sqrt(np.where(flat, 1.0, variance)))


def compare_daily_returns(a, b, *, days_per_year: int, reps: int = 5000, block_size: int = DAILY_BLOCK,
                          seed: int = 42) -> dict[str, Any]:
    """a minus b on the same days, with 95% intervals from drawing the same days for both."""
    values = np.column_stack([np.asarray(a, dtype=float), np.asarray(b, dtype=float)])
    if not np.isfinite(values).all():
        raise ValueError("compare_daily_returns needs finite returns on the same days")
    if not (values.std(axis=0) > 0).all():
        raise ValueError("compare_daily_returns needs non-constant returns")
    root = math.sqrt(days_per_year)
    counts = _day_counts(len(values), reps, block_size, seed)
    sharpes = _resampled_sharpe(values, counts) * root
    means = counts @ (values[:, 0] - values[:, 1]) / len(values) * 1e4
    observed = values.mean(axis=0) / values.std(axis=0, ddof=1) * root
    return {
        "Sharpe Difference": float(observed[0] - observed[1]),
        "Sharpe Difference 95% Interval": [float(x) for x in np.quantile(sharpes[:, 0] - sharpes[:, 1], [0.025, 0.975])],
        "Mean Daily Return Difference [bp]": float((values[:, 0] - values[:, 1]).mean() * 1e4),
        "Mean Daily Return Difference 95% Interval [bp]": [float(x) for x in np.quantile(means, [0.025, 0.975])],
        "Daily Correlation": float(np.corrcoef(values.T)[0, 1]),
    }


def trials_adjusted_sharpe(strategy, trials: np.ndarray, *, days_per_year: int, reps: int = 5000,
                           block_size: int = DAILY_BLOCK, seed: int = 42) -> dict[str, Any]:
    """Sharpe left after allowing for the best of all trials being lucky.

    Every column (the strategy is always one of them) is shifted to mean zero and the same days are drawn for all, so
    trials that move alike count as few. The adjusted p is how often the best trial, each measured in its own
    standard errors, reaches the strategy's value. That p is turned back into a Sharpe.
    It is done twice and the lower Sharpe is kept: with each sample's own spread (needed when rare big losses are
    missing from a lucky sample) and with the full period's spread (needed for strategies that trade on few days).
    """
    chosen = np.asarray(strategy, dtype=float)
    values = np.column_stack([chosen, np.asarray(trials, dtype=float).reshape(len(chosen), -1)])
    if not np.isfinite(values).all():
        raise ValueError("trials_adjusted_sharpe needs finite returns on the same days")
    spread = values.std(axis=0, ddof=1)
    if not (spread > 0).all():
        raise ValueError(f"{int((spread <= 0).sum())} column(s) have constant returns")
    root = math.sqrt(days_per_year)
    observed = float(chosen.mean() / spread[0])
    centered = (values - values.mean(axis=0)) / spread
    counts = _day_counts(len(values), reps, block_size, seed)
    results = []
    for null in (_resampled_sharpe(centered, counts), counts @ centered / len(values)):
        errors = null.std(axis=0, ddof=1)
        z = observed / errors[0]
        hits = int(((null / errors).max(axis=1) >= z).sum())
        p = (1 + hits) / (1 + reps)
        reached = NormalDist().inv_cdf(1.0 - p) if hits < reps else 0.0
        results.append({
            "Sharpe": observed * root,
            "Sharpe Standard Error": float(errors[0] * root),
            "Trials Read": int(values.shape[1] - 1),
            "Mean Best Sharpe From Luck": float(null.max(axis=1).mean() * root),
            "Adjusted P": p,
            "Adjusted Sharpe": float(max(0.0, min(z, reached)) * errors[0] * root),
            "Adjusted Sharpe Is Lower Bound": bool(hits == 0 and z > reached),
        })
    return min(results, key=lambda result: result["Adjusted Sharpe"])


def _daily_stats(returns: pd.Series, equity: pd.Series | None, days_per_year: int) -> dict[str, float]:
    values = returns.to_numpy(dtype=float)
    loss = _max_drawdown_loss_pct(values)
    if equity is not None:
        # keep the last value before the first day as the starting point, then every original bar
        begin, end = returns.index[0], returns.index[-1] + pd.Timedelta(days=1)
        inside = equity[(equity.index >= begin) & (equity.index < end)]
        loss = _max_drawdown_loss_pct(
            pd.concat([equity[equity.index < begin].iloc[-1:], inside]).pct_change().dropna().to_numpy(dtype=float))
    return {"Sharpe": float(values.mean() / values.std(ddof=1) * math.sqrt(days_per_year)),
            "CAGR [%]": _cagr_from_returns(values, days_per_year) * 100.0, "Max Drawdown Loss [%]": loss,
            "Drawdown Bars": "daily" if equity is None else "original"}


def _run_daily(args: argparse.Namespace) -> int:
    if not (args.compare_to or args.trials):
        raise SystemExit("--strategy needs --compare-to, --trials or both")
    if not args.out_dir:
        raise SystemExit("--strategy needs --out-dir")
    if args.n_trials is not None:
        raise SystemExit("--n-trials belongs to --backtest-dir; with --strategy give the tried returns as --trials")
    reps = 5000 if args.bootstrap_reps is None else args.bootstrap_reps
    block = DAILY_BLOCK if str(args.block_size).lower() == "auto" else int(args.block_size)
    if reps < 100 or block <= 0:
        raise SystemExit("--strategy needs at least 100 bootstrap-reps and a positive block-size (days)")
    begin = pd.Timestamp(args.start_date).normalize() if args.start_date else None
    end = pd.Timestamp(args.end_date).normalize() if args.end_date else None

    table, equity = read_daily_source(args.strategy)
    strategy = _one_strategy(table, args.strategy, begin, end)
    other = other_equity = None
    if args.compare_to:
        table, other_equity = read_daily_source(args.compare_to)
        other = _one_strategy(table, args.compare_to, begin, end)
        low, high = max(strategy.index[0], other.index[0]), min(strategy.index[-1], other.index[-1])
        strategy, other = strategy.loc[low:high], other.loc[low:high]
        gap = strategy.index.symmetric_difference(other.index)
        if len(gap):
            raise ValueError(f"The two strategies differ in {len(gap)} day(s), first {gap[0].date()}")
    if len(strategy) < MIN_BLOCKS * block:
        raise ValueError(f"Only {len(strategy)} common days; {block}-day blocks need at least {MIN_BLOCKS * block}")
    if not args.not_binance_alts:
        refuse_holdout_rows(strategy.index, ["ALT/USDT:USDT"])
    per_year = args.days_per_year or _infer_days_per_year(strategy.index)
    options = {"days_per_year": per_year, "reps": reps, "block_size": block, "seed": int(args.random_seed)}

    result: dict[str, Any] = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(), "strategy_source": str(args.strategy),
        "start": strategy.index[0].date().isoformat(), "end": strategy.index[-1].date().isoformat(),
        "days": len(strategy), "bootstrap": "stationary", **options,
        "strategy": _daily_stats(strategy, equity, per_year),
    }
    if len(strategy) < FEW_BLOCKS * block:
        result["warning"] = (f"Only {len(strategy) // block} blocks: intervals are too narrow and luck looks smaller than "
                             f"it is (about {FEW_BLOCKS} blocks are needed)")
    if other is not None:
        result["compare_to_source"] = str(args.compare_to)
        result["compare_to"] = _daily_stats(other, other_equity, per_year)
        result["difference"] = compare_daily_returns(strategy, other, **options)
    if args.trials:
        tried = pd.concat([_require_days(read_daily_source(source)[0], strategy.index) for source in args.trials], axis=1)
        result["trial_sources"] = list(map(str, args.trials))
        result["trials"] = trials_adjusted_sharpe(strategy, tried.to_numpy(dtype=float), **options)
    out_dir = _resolve_path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    (out_dir / "strategy_check.json").write_text(text, encoding="utf-8")
    print(text)
    return 0


def _infer_grid_name(backtest_dir: Path) -> str:
    if backtest_dir.name.lower() != "backtest" or len(backtest_dir.parents) < 2:
        raise ValueError(
            "Cannot infer grid name; expected path ending in <grid>/<candidate>/backtest. "
            "Provide --out-dir explicitly."
        )
    return backtest_dir.parent.parent.name


def _default_out_dir(backtest_dirs: list[Path]) -> Path:
    grid_names = {_infer_grid_name(path) for path in backtest_dirs}
    if len(grid_names) != 1:
        raise ValueError("Default output requires all candidates to belong to the same grid; provide --out-dir")
    return ROOT_DIR / "data" / "research" / "uncertainty" / next(iter(grid_names))


def main() -> int:
    args = build_parser().parse_args()
    if bool(args.strategy) == bool(args.backtest_dir):
        raise SystemExit("Give either --backtest-dir or --strategy")
    if args.strategy:
        return _run_daily(args)
    if args.compare_to or args.trials or args.days_per_year or args.not_binance_alts:
        raise SystemExit("--compare-to, --trials, --days-per-year and --not-binance-alts need --strategy")
    if args.bootstrap_reps is None:
        args.bootstrap_reps = 1000
    if args.bootstrap_reps <= 0:
        raise SystemExit("bootstrap-reps must be positive")

    start_date = pd.Timestamp(args.start_date).normalize() if args.start_date else None
    end_date = pd.Timestamp(args.end_date).normalize() if args.end_date else None
    if start_date is not None and end_date is not None and start_date > end_date:
        raise SystemExit("start-date must not be after end-date")

    backtest_dirs = [_resolve_path(value) for value in args.backtest_dir]
    out_dir = _resolve_path(args.out_dir) if args.out_dir else _default_out_dir(backtest_dirs)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    metadata_candidates: list[dict[str, Any]] = []
    for candidate_index, backtest_dir in enumerate(backtest_dirs):
        if not backtest_dir.is_dir():
            raise FileNotFoundError(f"Backtest directory does not exist: {backtest_dir}")
        summary = _read_summary(backtest_dir / "summary.csv")
        annualization_factor = _annualization_factor(summary)
        strategy_curve_path = resolve_backtest_artifact(backtest_dir / "equity_curve.csv", prefer_summary=True)
        benchmark_curve_path = resolve_backtest_artifact(backtest_dir / "benchmark_curve.csv", prefer_summary=True)
        returns, aligned = _aligned_returns(
            backtest_dir,
            start_date=start_date,
            end_date=end_date,
        )
        block_size, auto_block_size_raw = _resolve_block_size(returns, str(args.block_size))
        candidate_seed = int(args.random_seed) + candidate_index
        candidate_label = backtest_dir.parent.name
        benchmark_label = str(summary.get("Benchmark Market", ""))

        row: dict[str, Any] = {
            "candidate_label": candidate_label,
            "source_backtest_dir": str(backtest_dir),
            "benchmark_label": benchmark_label,
            "benchmark_source": "backtest_artifact",
            "start": pd.Timestamp(aligned.index[0]).isoformat(),
            "end": pd.Timestamp(aligned.index[-1]).isoformat(),
            "common_observations": int(len(aligned)),
            "return_observations": int(len(returns)),
            "annualization_factor": int(annualization_factor),
            "bootstrap_reps": int(args.bootstrap_reps),
            "block_size": int(block_size),
            "block_size_mode": "auto" if str(args.block_size).lower() == "auto" else "manual",
            "random_seed": candidate_seed,
        }
        row.update(_observed_stats(aligned, annualization_factor))
        if args.n_trials is not None:
            deflated = deflated_sharpe(returns["strategy"].to_numpy(dtype=float), args.n_trials)
            row.update({
                "DSR Trials": deflated["n_trials"],
                "DSR Per-Period Sharpe": deflated["sr"],
                "DSR Expected Max Sharpe": deflated["sr0"],
                "DSR Skew": deflated["skew"],
                "DSR Kurtosis": deflated["kurt"],
                "Deflated Sharpe Probability": deflated["dsr"],
            })
        row.update(
            compute_bootstrap_uncertainty(
                returns,
                annualization_factor=annualization_factor,
                bootstrap_reps=int(args.bootstrap_reps),
                block_size=block_size,
                random_seed=candidate_seed,
            )
        )
        rows.append(row)
        metadata_candidates.append(
            {
                "candidate_label": candidate_label,
                "source_backtest_dir": str(backtest_dir),
                "equity_curve_path": str(strategy_curve_path),
                "equity_curve_csv": str(strategy_curve_path) if strategy_curve_path.suffix == ".csv" else None,
                "benchmark_source": "backtest_artifact",
                "benchmark_curve_path": str(benchmark_curve_path),
                "benchmark_curve_csv": str(benchmark_curve_path) if benchmark_curve_path.suffix == ".csv" else None,
                "benchmark_label": benchmark_label,
                "summary_csv": str(backtest_dir / "summary.csv"),
                "auto_block_size_raw_stationary_median": auto_block_size_raw,
                "resolved_block_size": block_size,
                "random_seed": candidate_seed,
            }
        )

    summary_path = out_dir / "candidate_uncertainty_summary.csv"
    pd.DataFrame(rows).to_csv(summary_path, index=False, encoding="utf-8-sig")
    metadata = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "method": "paired_stationary_block_bootstrap",
        "candidate_count": len(rows),
        "bootstrap_reps": int(args.bootstrap_reps),
        "requested_block_size": str(args.block_size),
        "base_random_seed": int(args.random_seed),
        "requested_start_date": start_date.date().isoformat() if start_date is not None else None,
        "requested_end_date": end_date.date().isoformat() if end_date is not None else None,
        "benchmark": {"source": "backtest_artifact"},
        "definitions": {
            "Bootstrap Strategy CAGR P05 [%]": "5th percentile of bootstrapped strategy CAGR",
            "Bootstrap Excess CAGR P05 [pp]": (
                "5th percentile of strategy CAGR minus benchmark CAGR in percentage points"
            ),
            "Bootstrap Benchmark Underperformance Probability [%]": (
                "Share of samples where terminal strategy wealth is below terminal benchmark wealth"
            ),
            "Bootstrap MDD Loss P95 [%]": "95th percentile of positive maximum drawdown magnitude",
            "Bootstrap Drawdown Duration P95 Bars": (
                "95th percentile of the longest peak-to-recovery episode, including an unresolved final episode"
            ),
        },
        "candidates": metadata_candidates,
        "output_summary_csv": str(summary_path),
    }
    if args.n_trials is not None:
        metadata["n_trials"] = float(args.n_trials)
        metadata["definitions"]["Deflated Sharpe Probability"] = (
            "Bailey-Lopez de Prado DSR on per-period strategy returns; trial Sharpe variance 1/T, "
            "kurtosis non-excess"
        )
    (out_dir / "run_metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Wrote uncertainty analysis for {len(rows)} candidate(s) to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
