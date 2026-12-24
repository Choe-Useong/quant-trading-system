"""One backtest run after its target weights exist: prices, engine, summary, files.

The single run, the candidate grid and the walk-forward windows build their
weights differently, then all call this module. An output added here reaches
every run path.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from lib.backtest_engine_v2 import (
    BacktestResultV2,
    record_data_policy_audit_v2,
    record_execution_availability_summary_v2,
    resolve_benchmark_curve_v2,
    run_backtest_v2,
    write_backtest_analysis_v2,
    write_backtest_frame,
)
from lib.candidate_targets_v2 import _prune_inactive_target_columns, _resolve_prune_inactive_price_columns
from lib.performance_v2 import (
    benchmark_comparison_period_summary,
    benchmark_summary,
    build_benchmark_comparison_curves,
    compute_benchmark_regression_stats,
    compute_drawdown_recovery_stats,
    compute_excess_curves,
    compute_factor_regression_stats,
    compute_information_ratio,
    compute_recent_1y_stats,
    compute_recent_2y_stats,
    compute_recent_extra_period_stats,
    compute_return_series,
    compute_rolling_information_ratio,
    infer_timeframe,
    load_price_frame,
    periods_per_day_for_timeframe,
    resolve_periods_per_year,
    resolve_risk_free_returns,
    strategy_performance_summary,
    summarize_rolling_information_ratio,
    timeframe_to_pandas_freq,
    write_summary_csv,
)
from lib.vectorbt_adapter import VectorBTSpec


@dataclass(frozen=True)
class RunSettings:
    """Account, price and benchmark settings of a rendered vectorbt_spec."""

    candle_dir: Path
    source_cache_dir: Path
    price_column: str
    init_cash: float
    fees: float
    slippage: float
    timeframe: Any
    periods_per_year: Any
    benchmark_market: str
    benchmark_mode: str
    benchmark_price_column: str
    benchmark_source_cache_dir: Path
    benchmark_fixed_weights: dict[str, Any] | None
    benchmark_rebalance_frequency: str
    benchmark_listed_normalize: bool
    risk_free_rate: Any = field(default=None)
    factor_regression: Any = field(default=None)

    @classmethod
    def from_payload(cls, payload: dict[str, Any], candle_dir: Path, source_cache_dir: Path) -> "RunSettings":
        price_column = str(payload.get("price_column", "trade_price"))
        return cls(
            candle_dir=candle_dir,
            source_cache_dir=source_cache_dir,
            price_column=price_column,
            init_cash=float(payload.get("init_cash", 1_000_000.0)),
            fees=float(payload.get("fees", 0.0)),
            slippage=float(payload.get("slippage", 0.0)),
            timeframe=payload.get("timeframe"),
            periods_per_year=payload.get("periods_per_year"),
            benchmark_market=str(payload.get("benchmark_market", "KRW-BTC")).upper(),
            benchmark_mode=str(payload.get("benchmark_mode", "single_market")),
            benchmark_price_column=str(payload.get("benchmark_price_column") or price_column),
            benchmark_source_cache_dir=Path(str(payload.get("benchmark_source_cache_dir") or source_cache_dir)),
            benchmark_fixed_weights=payload.get("benchmark_fixed_weights"),
            benchmark_rebalance_frequency=str(payload.get("benchmark_rebalance_frequency", "every_bar")),
            benchmark_listed_normalize=bool(payload.get("benchmark_listed_normalize", False)),
            risk_free_rate=payload.get("risk_free_rate"),
            factor_regression=payload.get("factor_regression"),
        )

    @property
    def benchmark_uses_strategy_prices(self) -> bool:
        return (
            self.benchmark_mode == "single_market"
            and self.benchmark_price_column == self.price_column
            and self.benchmark_source_cache_dir.resolve() == self.source_cache_dir.resolve()
        )


@dataclass
class BacktestRun:
    portfolio: Any
    summary: pd.Series
    equity_curve: pd.Series
    benchmark_curve: pd.Series
    excess_returns: pd.Series
    excess_equity_curve: pd.Series
    rolling_ir: pd.DataFrame


def cached_price_frame(
    price_frame_cache: dict,
    candle_dir: Path,
    source_cache_dir: Path,
    price_column: str,
    required_markets: list[str] | None,
    max_markets: int | None,
) -> pd.DataFrame:
    """Price frame for the requested markets from one cached frame per column.

    Explicit market lists are column slices of a cached superset that grows to
    the union of requests, so candidates and walk-forward windows with
    different market sets share one full-history frame instead of each adding
    one. The cache reader selects columns only (sorted, missing as NaN), so a
    slice equals a direct read. Callers receive their own frame.
    """
    if required_markets is None:
        key = (str(candle_dir), str(source_cache_dir), price_column, (), max_markets)
        frame = price_frame_cache.get(key)
        if frame is None:
            frame = load_price_frame(candle_dir, price_column, load_mode="wide", source_cache_dir=source_cache_dir)
            if max_markets is not None:
                frame = frame.reindex(columns=sorted(frame.columns)[:max_markets])
            price_frame_cache[key] = frame
        return frame
    requested = sorted({str(market).upper() for market in required_markets})
    key = ("superset", str(candle_dir), str(source_cache_dir), price_column, max_markets)
    superset = price_frame_cache.get(key)
    if superset is None or not set(requested).issubset(superset.columns):
        union = sorted(set(requested) | (set(superset.columns) if superset is not None else set()))
        # Release the old superset before reading its replacement.
        price_frame_cache.pop(key, None)
        superset = None
        superset = load_price_frame(candle_dir, price_column, load_mode="wide",
                                    source_cache_dir=source_cache_dir, market_columns=union)
        price_frame_cache[key] = superset
    return superset.reindex(columns=requested)


def load_separate_benchmark_prices(
    settings: RunSettings, price_frame_cache: dict | None = None, max_markets: int | None = None,
) -> pd.DataFrame | None:
    """Prices of a single-market benchmark that the strategy price frame does not hold, else None."""
    if settings.benchmark_mode != "single_market" or settings.benchmark_uses_strategy_prices:
        return None
    cache = {} if price_frame_cache is None else price_frame_cache
    markets = [settings.benchmark_market]
    key = (str(settings.candle_dir), str(settings.benchmark_source_cache_dir), settings.benchmark_price_column,
           tuple(markets), max_markets)
    frame = cache.get(key)
    if frame is None:
        frame = load_price_frame(settings.candle_dir, settings.benchmark_price_column, load_mode="wide",
                                 source_cache_dir=settings.benchmark_source_cache_dir, market_columns=markets)
        cache[key] = frame
    return frame


def load_run_prices(
    settings: RunSettings,
    payload: dict[str, Any],
    weight_frame: pd.DataFrame,
    *,
    universe_spec,
    weight_spec,
    sleeve_markets: list[str] | None,
    price_frame_cache: dict,
    max_markets: int | None,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame | None]:
    """(weights without inactive markets, strategy prices, separate benchmark prices).

    sleeve_markets: the markets strategy sleeves own; None for one strategy.
    """
    hedge_market = weight_spec.hedge.market if weight_spec is not None and weight_spec.hedge is not None else None
    prune_inactive = _resolve_prune_inactive_price_columns(
        payload, has_explicit_universe_markets=bool(universe_spec.allowed_markets))
    if sleeve_markets is not None:
        required = {str(column).upper() for column in sleeve_markets}
    elif prune_inactive:
        weight_frame = _prune_inactive_target_columns(
            weight_frame, keep_markets=set() if hedge_market is None else {hedge_market})
        required = {str(column).upper() for column in weight_frame.columns}
    elif universe_spec.allowed_markets:
        required = {str(market).upper() for market in universe_spec.allowed_markets}
    else:
        required = set()
    if hedge_market is not None:
        required.update([hedge_market] if prune_inactive else weight_frame.columns)
    if settings.benchmark_uses_strategy_prices:
        required.add(settings.benchmark_market)
    required.update(str(market).upper() for market in (settings.benchmark_fixed_weights or {}))
    price_frame = cached_price_frame(
        price_frame_cache, settings.candle_dir, settings.source_cache_dir, settings.price_column,
        sorted(required) if required else None, max_markets)
    return weight_frame, price_frame, load_separate_benchmark_prices(settings, price_frame_cache, max_markets)


def run_and_summarize(
    settings: RunSettings,
    payload: dict[str, Any],
    price_frame: pd.DataFrame,
    weight_frame: pd.DataFrame,
    benchmark_price_frame: pd.DataFrame | None,
    *,
    feature_frames: dict[str, pd.DataFrame],
    data_exclusions,
    trim_start_mode: str,
    trimmed_start_timestamp: pd.Timestamp | None,
    rolling_ir: bool | None,
    strategy_sleeves: list[dict[str, Any]] | None = None,
    prepared_cache: dict[str, Any] | None = None,
) -> BacktestRun:
    """Run the engine on trimmed frames and build every summary row.

    rolling_ir: True computes it, False leaves it empty, None also drops its summary rows.
    """
    if benchmark_price_frame is not None and not price_frame.empty:
        benchmark_price_frame = benchmark_price_frame.loc[
            (benchmark_price_frame.index >= price_frame.index.min())
            & (benchmark_price_frame.index <= price_frame.index.max())
        ]
    timeframe = infer_timeframe(settings.candle_dir, settings.timeframe)
    periods_per_year = resolve_periods_per_year(timeframe, settings.periods_per_year)
    periods_per_day = periods_per_day_for_timeframe(timeframe)
    pandas_freq = timeframe_to_pandas_freq(timeframe)
    init_cash = settings.init_cash
    spec = VectorBTSpec(price_column=settings.price_column, init_cash=init_cash, fees=settings.fees,
                        slippage=settings.slippage, freq=pandas_freq)

    engine_options = {}
    if prepared_cache is not None and str(payload.get("engine", "vectorbt")).lower() == "numba_futures":
        engine_options["prepared_cache"] = prepared_cache
    portfolio = run_backtest_v2(
        price_frame=price_frame,
        target_weight_frame=weight_frame,
        spec=spec,
        payload=payload,
        source_cache_dir=settings.source_cache_dir,
        timeframe=timeframe,
        feature_frames=feature_frames,
        **engine_options,
    )
    record_data_policy_audit_v2(portfolio, data_exclusions)
    if strategy_sleeves is not None and isinstance(portfolio, BacktestResultV2) and portfolio.metadata is not None:
        portfolio.metadata["strategy_sleeves"] = strategy_sleeves

    summary = portfolio.stats(settings={"freq": pandas_freq})
    summary = record_execution_availability_summary_v2(portfolio, summary)
    if "Benchmark Return [%]" in summary.index:
        summary = summary.rename(index={"Benchmark Return [%]": "VectorBT Benchmark Return [%]"})
    equity_curve = portfolio.value()
    benchmark_curve, benchmark_label = resolve_benchmark_curve_v2(
        source_cache_dir=settings.source_cache_dir,
        benchmark_source_cache_dir=settings.benchmark_source_cache_dir,
        benchmark_price_column=settings.benchmark_price_column,
        price_frame=price_frame,
        portfolio=portfolio,
        init_cash=init_cash,
        benchmark_mode=settings.benchmark_mode,
        benchmark_market=settings.benchmark_market,
        benchmark_price_frame=benchmark_price_frame,
        vectorbt_spec=spec,
        benchmark_fixed_weights=settings.benchmark_fixed_weights,
        benchmark_rebalance_frequency=settings.benchmark_rebalance_frequency,
        benchmark_listed_normalize=settings.benchmark_listed_normalize,
    )
    comparison_curve, benchmark_curve = build_benchmark_comparison_curves(equity_curve, benchmark_curve, init_cash)
    risk_free_returns, risk_free_stats = resolve_risk_free_returns(
        settings.risk_free_rate, equity_curve.index.union(benchmark_curve.index), periods_per_year)
    strategy_returns = compute_return_series(comparison_curve)
    benchmark_returns = compute_return_series(benchmark_curve)
    excess_returns, excess_equity_curve = compute_excess_curves(comparison_curve, benchmark_curve, init_cash)
    rolling_frame = pd.DataFrame(index=excess_returns.index)
    if rolling_ir:
        rolling_frame = compute_rolling_information_ratio(
            excess_returns, periods_per_day=periods_per_day, annualization_factor=periods_per_year)

    strategy_stats = strategy_performance_summary(
        equity_curve, annualization_factor=periods_per_year, initial_cash=init_cash, risk_free=risk_free_returns)
    for name, value in strategy_stats.items():
        summary.loc[name] = value
    summary.loc["Load Mode"] = "wide"
    summary.loc["Weights CSV Format"] = "wide"
    summary.loc["Trim Start Mode"] = trim_start_mode
    if trimmed_start_timestamp is not None:
        summary.loc["Trimmed Start Timestamp"] = trimmed_start_timestamp.isoformat()
    summary.loc["Timeframe"] = timeframe
    summary.loc["Periods Per Year"] = periods_per_year
    summary.loc["Benchmark Price Column"] = settings.benchmark_price_column
    summary.loc["Benchmark Source Cache Dir"] = str(settings.benchmark_source_cache_dir)
    curves = (comparison_curve, benchmark_curve)
    parts = [
        summary,
        benchmark_comparison_period_summary(comparison_curve, annualization_factor=periods_per_year),
        benchmark_summary(benchmark_curve, init_cash, benchmark_label, annualization_factor=periods_per_year,
                          benchmark_mode=settings.benchmark_mode, risk_free=risk_free_returns),
        compute_information_ratio(strategy_returns, benchmark_returns, annualization_factor=periods_per_year),
        compute_benchmark_regression_stats(strategy_returns, benchmark_returns,
                                           annualization_factor=periods_per_year, risk_free=risk_free_returns),
        compute_factor_regression_stats(equity_curve, settings.factor_regression, periods_per_year),
        compute_recent_1y_stats(*curves, annualization_factor=periods_per_year),
        compute_recent_2y_stats(*curves, annualization_factor=periods_per_year),
        compute_recent_extra_period_stats(*curves, annualization_factor=periods_per_year),
        risk_free_stats,
        compute_drawdown_recovery_stats(equity_curve),
    ]
    if rolling_ir is not None:
        parts.append(summarize_rolling_information_ratio(rolling_frame))
    return BacktestRun(portfolio, pd.concat(parts), equity_curve, benchmark_curve,
                       excess_returns, excess_equity_curve, rolling_frame)


def add_analysis_rows(run: BacktestRun, directory: Path, init_cash: float, artifact_format: str) -> None:
    """Append the trade analysis rows, writing the analysis files they come from."""
    run.summary.loc["Artifact Format"] = artifact_format
    run.summary = pd.concat([run.summary, write_backtest_analysis_v2(
        run.portfolio, directory, equity_curve=run.equity_curve, init_cash=init_cash)])


def save_run_artifacts(
    run: BacktestRun, directory: Path, artifact_format: str, *, excess_returns: bool = False, rolling_ir: bool = False,
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    if isinstance(run.portfolio, BacktestResultV2):
        run.portfolio.save_artifacts(directory, artifact_format=artifact_format)
    if getattr(run.portfolio, "execution_availability_audit", None) is not None:
        (directory / "execution_availability_audit.json").write_text(
            json.dumps(run.portfolio.execution_availability_audit, ensure_ascii=False, indent=2), encoding="utf-8")
    curves = {"equity_curve": run.equity_curve, "benchmark_curve": run.benchmark_curve,
              "excess_equity_curve": run.excess_equity_curve}
    if excess_returns:
        curves["excess_returns"] = run.excess_returns
    if rolling_ir:
        curves["rolling_information_ratio"] = run.rolling_ir
    for name, frame in curves.items():
        write_backtest_frame(directory / f"{name}.csv", frame, artifact_format=artifact_format)
    # Publish the selected format after its files have been written. This
    # lets readers distinguish current output from older files in the folder.
    write_summary_csv(directory / "summary.csv", run.summary)
