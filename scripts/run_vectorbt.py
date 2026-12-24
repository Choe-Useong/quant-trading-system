#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib.holdout_guard import refuse_holdout_rows
from lib.performance_v2 import (
    benchmark_comparison_period_summary,
    benchmark_summary,
    build_benchmark_comparison_curves,
    compute_benchmark_regression_stats,
    compute_drawdown_recovery_stats,
    compute_excess_curves,
    compute_information_ratio,
    compute_recent_1y_stats,
    compute_recent_2y_stats,
    compute_return_series,
    compute_rolling_information_ratio,
    infer_timeframe,
    load_all_candles,
    load_price_frame,
    periods_per_day_for_timeframe,
    print_summary,
    resolve_benchmark_curve,
    resolve_periods_per_year,
    strategy_performance_summary,
    summarize_rolling_information_ratio,
    timeframe_to_pandas_freq,
    trim_frames_to_first_weight,
    write_summary_csv,
)
from lib.storage import read_table
from lib.vectorbt_adapter import (
    VectorBTSpec,
    build_target_weight_frame,
    build_target_weight_frame_from_wide_csv,
    run_portfolio_from_target_weights,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run vectorbt portfolio simulation from candle CSVs and target weight CSV."
    )
    parser.add_argument(
        "--candle-dir",
        "--daily-dir",
        dest="candle_dir",
        default="data/upbit/daily",
        help="Directory containing per-market candle CSV files",
    )
    parser.add_argument(
        "--source-cache-dir",
        default="",
        help="Optional wide-parquet source cache directory, e.g. data/upbit_research_cache/60",
    )
    parser.add_argument(
        "--benchmark-source-cache-dir",
        default="",
        help="Optional wide source cache used only for a single-market benchmark",
    )
    parser.add_argument(
        "--load-mode",
        choices=["auto", "candles", "wide"],
        default="auto",
        help="auto/wide: dataframe-first loading, candles: legacy CandleRow loading",
    )
    parser.add_argument(
        "--weights-csv",
        "--weights-path",
        required=True,
        help="Weights table path (.csv or .parquet), sparse or wide format",
    )
    parser.add_argument(
        "--price-column",
        default="trade_price",
        help="CandleRow field to use as the close price input",
    )
    parser.add_argument(
        "--init-cash",
        type=float,
        default=1_000_000.0,
        help="Initial cash for the portfolio",
    )
    parser.add_argument(
        "--fees",
        type=float,
        default=0.0,
        help="Per-order proportional fees passed to vectorbt",
    )
    parser.add_argument(
        "--slippage",
        type=float,
        default=0.0,
        help="Per-order proportional slippage passed to vectorbt",
    )
    parser.add_argument(
        "--out-dir",
        default="data/backtest/vectorbt",
        help="Directory to write result CSVs",
    )
    parser.add_argument(
        "--show-plot",
        action="store_true",
        help="Show equity curve plot in a browser window",
    )
    parser.add_argument(
        "--plot-html",
        default="comparison_plot.html",
        help="HTML filename for the comparison plot inside out-dir",
    )
    parser.add_argument(
        "--save-rolling-ir-csv",
        action="store_true",
        help="Write rolling_information_ratio.csv to out-dir; disabled by default to reduce output size",
    )
    parser.add_argument(
        "--benchmark-market",
        default="KRW-BTC",
        help="Market to use for buy-and-hold benchmark",
    )
    parser.add_argument(
        "--benchmark-price-column",
        default="",
        help="Optional source column for single_market benchmark prices. Defaults to --price-column.",
    )
    parser.add_argument(
        "--benchmark-mode",
        choices=["single_market", "portfolio_group", "portfolio_group_rebalance"],
        default="single_market",
        help="single_market uses benchmark_market buy-and-hold, portfolio_group uses vectorbt grouped buy-and-hold, portfolio_group_rebalance uses a rebalanced portfolio baseline",
    )
    parser.add_argument(
        "--benchmark-fixed-weights-json",
        default="",
        help="Optional JSON object of fixed weights for portfolio_group_rebalance benchmark, e.g. {\"KRW-BTC\":0.5,\"KRW-ETH\":0.5}",
    )
    parser.add_argument(
        "--benchmark-rebalance-frequency",
        choices=["every_bar", "daily", "weekly", "monthly", "quarterly", "semiannual"],
        default="every_bar",
        help="Rebalance frequency for portfolio_group_rebalance benchmark",
    )
    parser.add_argument(
        "--benchmark-listed-normalize",
        action="store_true",
        help="For portfolio_group_rebalance, normalize benchmark weights across markets with a valid price at each rebalance timestamp",
    )
    parser.add_argument(
        "--timeframe",
        default=None,
        help="Timeframe label such as daily, 240m, or 60m; omitted means infer from candle-dir",
    )
    parser.add_argument(
        "--periods-per-year",
        type=int,
        default=None,
        help="Annualization periods per year; omitted means infer from timeframe",
    )
    parser.add_argument("--strategy-family", default="", help="Optional strategy family metadata")
    parser.add_argument("--strategy-label", default="", help="Optional strategy label metadata")
    parser.add_argument("--asset-scope", default="", help="Optional asset scope metadata")
    parser.add_argument(
        "--parameter-metadata-json",
        default="",
        help="Optional JSON file containing parameter_* metadata fields to write into summary.csv",
    )
    parser.add_argument(
        "--trim-start-mode",
        choices=["first_weight", "none"],
        default="first_weight",
        help="Trim the simulation start to the first timestamp with non-zero target weights; default is first_weight",
    )
    return parser


def resolve_load_mode(load_mode: str) -> str:
    if load_mode == "auto":
        return "wide"
    return load_mode


def detect_weight_csv_format(weights_csv: Path) -> str:
    if weights_csv.suffix.lower() == ".parquet":
        columns = set(pd.read_parquet(weights_csv).columns)
    else:
        header = pd.read_csv(weights_csv, nrows=0, encoding="utf-8-sig")
        columns = set(header.columns)
    if {"date_utc", "market", "target_weight"}.issubset(columns):
        return "sparse"
    if "date_utc" in columns:
        return "wide"
    raise ValueError(f"Unsupported weights CSV format: {weights_csv}")


def write_equity_csv(path: Path, portfolio) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(portfolio, pd.Series):
        portfolio.to_frame(name=portfolio.name or "value").to_csv(path, encoding="utf-8-sig")
    else:
        portfolio.to_csv(path, encoding="utf-8-sig")


def _as_single_series(curve, label: str) -> pd.Series:
    if isinstance(curve, pd.DataFrame):
        if curve.shape[1] != 1:
            raise ValueError(f"{label} must contain exactly one curve")
        return curve.iloc[:, 0]
    return curve


def build_comparison_figure(equity_curve, benchmark_curve: pd.Series | None = None) -> go.Figure:
    series = _as_single_series(equity_curve, "equity_curve")
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=series.index,
            y=series.values,
            mode="lines",
            name="Strategy",
        )
    )
    if benchmark_curve is not None:
        benchmark_series = _as_single_series(benchmark_curve, "benchmark_curve")
        fig.add_trace(
            go.Scatter(
                x=benchmark_series.index,
                y=benchmark_series.values,
                mode="lines",
                name=str(benchmark_series.name or "Benchmark"),
            )
        )
    fig.update_layout(
        title="Strategy vs Benchmark",
        xaxis_title="Date",
        yaxis_title="Portfolio Value",
    )
    return fig


def show_equity_plot(
    equity_curve,
    benchmark_curve: pd.Series | None = None,
    html_path: Path | None = None,
) -> None:
    fig = build_comparison_figure(equity_curve, benchmark_curve)
    if html_path is not None:
        html_path.parent.mkdir(parents=True, exist_ok=True)
        fig.write_html(str(html_path), auto_open=False)
        webbrowser.open(html_path.resolve().as_uri())
        return
    fig.show()


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    candle_dir = Path(args.candle_dir)
    source_cache_dir = Path(args.source_cache_dir) if args.source_cache_dir else None
    timeframe = infer_timeframe(Path(args.candle_dir), args.timeframe)
    periods_per_year = resolve_periods_per_year(timeframe, args.periods_per_year)
    periods_per_day = periods_per_day_for_timeframe(timeframe)
    pandas_freq = timeframe_to_pandas_freq(timeframe)
    parameter_metadata: dict[str, str | int | float] = {}
    if args.parameter_metadata_json:
        parameter_metadata = json.loads(Path(args.parameter_metadata_json).read_text(encoding="utf-8-sig"))

    resolved_load_mode = resolve_load_mode(args.load_mode)
    candle_rows = None
    price_frame = load_price_frame(
        candle_dir,
        args.price_column,
        load_mode=resolved_load_mode,
        source_cache_dir=source_cache_dir,
    )
    if resolved_load_mode != "wide":
        candle_rows = load_all_candles(candle_dir)
        if not candle_rows:
            raise SystemExit(f"No candle rows found in {args.candle_dir}")
    elif price_frame.empty:
        raise SystemExit(f"No price rows found in {args.candle_dir}")
    benchmark_price_column = str(args.benchmark_price_column or args.price_column)
    benchmark_market = str(args.benchmark_market).upper()
    benchmark_source_cache_dir = (
        Path(args.benchmark_source_cache_dir) if args.benchmark_source_cache_dir else source_cache_dir
    )
    benchmark_uses_strategy_price_frame = (
        args.benchmark_mode == "single_market"
        and benchmark_price_column == args.price_column
        and benchmark_source_cache_dir == source_cache_dir
    )
    benchmark_price_frame = None
    if args.benchmark_mode == "single_market" and not benchmark_uses_strategy_price_frame:
        benchmark_price_frame = load_price_frame(
            candle_dir,
            benchmark_price_column,
            load_mode="wide" if args.benchmark_source_cache_dir else resolved_load_mode,
            source_cache_dir=benchmark_source_cache_dir,
            market_columns=[benchmark_market],
        )
        if benchmark_price_frame.empty:
            raise SystemExit(f"No benchmark price rows found for {benchmark_price_column}")
    weight_csv_format = detect_weight_csv_format(Path(args.weights_csv))
    if weight_csv_format == "wide":
        target_weight_frame = build_target_weight_frame_from_wide_csv(
            args.weights_csv,
            price_frame,
        )
    else:
        weight_rows = read_table(Path(args.weights_csv))
        if not weight_rows:
            raise SystemExit(f"No weight rows found in {args.weights_csv}")
        target_weight_frame = build_target_weight_frame(weight_rows, price_frame)
    trimmed_start_timestamp = None
    if args.trim_start_mode == "first_weight":
        price_frame, target_weight_frame, trimmed_start_timestamp = trim_frames_to_first_weight(
            price_frame,
            target_weight_frame,
        )
        if benchmark_price_frame is not None and trimmed_start_timestamp is not None:
            benchmark_price_frame = benchmark_price_frame.loc[benchmark_price_frame.index >= trimmed_start_timestamp]
    if benchmark_price_frame is not None and not price_frame.empty:
        benchmark_price_frame = benchmark_price_frame.loc[
            (benchmark_price_frame.index >= price_frame.index.min())
            & (benchmark_price_frame.index <= price_frame.index.max())
        ]
    refuse_holdout_rows(price_frame.index, target_weight_frame.columns)
    portfolio = run_portfolio_from_target_weights(
        price_frame=price_frame,
        target_weight_frame=target_weight_frame,
        spec=VectorBTSpec(
            price_column=args.price_column,
            init_cash=args.init_cash,
            fees=args.fees,
            slippage=args.slippage,
            freq=pandas_freq,
        ),
    )

    out_dir = Path(args.out_dir)
    summary = portfolio.stats(settings={"freq": pandas_freq})
    if "Benchmark Return [%]" in summary.index:
        summary = summary.rename(index={"Benchmark Return [%]": "VectorBT Benchmark Return [%]"})
    equity_curve = portfolio.value()
    benchmark_fixed_weights = (
        json.loads(args.benchmark_fixed_weights_json)
        if args.benchmark_fixed_weights_json
        else None
    )
    benchmark_curve, benchmark_label = resolve_benchmark_curve(
        price_frame=price_frame,
        portfolio=portfolio,
        init_cash=args.init_cash,
        benchmark_mode=args.benchmark_mode,
        benchmark_market=benchmark_market,
        benchmark_price_frame=benchmark_price_frame,
        vectorbt_spec=VectorBTSpec(
            price_column=args.price_column,
            init_cash=args.init_cash,
            fees=args.fees,
            slippage=args.slippage,
            freq=pandas_freq,
        ),
        benchmark_fixed_weights=benchmark_fixed_weights,
        benchmark_rebalance_frequency=args.benchmark_rebalance_frequency,
        benchmark_listed_normalize=bool(args.benchmark_listed_normalize),
    )
    comparison_equity_curve, aligned_benchmark_curve = build_benchmark_comparison_curves(
        equity_curve,
        benchmark_curve,
        args.init_cash,
    )
    benchmark_stats = benchmark_summary(
        aligned_benchmark_curve,
        args.init_cash,
        benchmark_label,
        annualization_factor=periods_per_year,
        benchmark_mode=args.benchmark_mode,
    )
    comparison_period_stats = benchmark_comparison_period_summary(
        comparison_equity_curve,
        annualization_factor=periods_per_year,
    )
    strategy_returns = compute_return_series(equity_curve)
    comparison_strategy_returns = compute_return_series(comparison_equity_curve)
    benchmark_returns = compute_return_series(aligned_benchmark_curve)
    ir_stats = compute_information_ratio(
        comparison_strategy_returns,
        benchmark_returns,
        annualization_factor=periods_per_year,
    )
    regression_stats = compute_benchmark_regression_stats(
        comparison_strategy_returns,
        benchmark_returns,
        annualization_factor=periods_per_year,
    )
    excess_returns, excess_equity_curve = compute_excess_curves(
        comparison_equity_curve,
        aligned_benchmark_curve,
        args.init_cash,
    )
    rolling_ir = compute_rolling_information_ratio(
        excess_returns,
        periods_per_day=periods_per_day,
        annualization_factor=periods_per_year,
    )
    recent_1y_stats = compute_recent_1y_stats(
        comparison_equity_curve,
        aligned_benchmark_curve,
        annualization_factor=periods_per_year,
    )
    recent_2y_stats = compute_recent_2y_stats(
        comparison_equity_curve,
        aligned_benchmark_curve,
        annualization_factor=periods_per_year,
    )
    rolling_ir_summary = summarize_rolling_information_ratio(rolling_ir)
    strategy_stats = strategy_performance_summary(
        equity_curve,
        annualization_factor=periods_per_year,
        initial_cash=args.init_cash,
    )
    for metric_name, metric_value in strategy_stats.items():
        summary.loc[metric_name] = metric_value
    summary.loc["Load Mode"] = resolved_load_mode
    summary.loc["Weights CSV Format"] = weight_csv_format
    summary.loc["Trim Start Mode"] = args.trim_start_mode
    if trimmed_start_timestamp is not None:
        summary.loc["Trimmed Start Timestamp"] = trimmed_start_timestamp.isoformat()
    summary.loc["Timeframe"] = timeframe
    summary.loc["Benchmark Price Column"] = benchmark_price_column
    summary.loc["Benchmark Source Cache Dir"] = (
        str(benchmark_source_cache_dir) if benchmark_source_cache_dir is not None else ""
    )
    summary.loc["Periods Per Year"] = periods_per_year
    if args.strategy_family:
        summary.loc["Strategy Family"] = args.strategy_family
    if args.strategy_label:
        summary.loc["Strategy Label"] = args.strategy_label
    if args.asset_scope:
        summary.loc["Asset Scope"] = args.asset_scope
    for key, value in parameter_metadata.items():
        if str(key).startswith("parameter_"):
            summary.loc[str(key)] = value
    summary = pd.concat(
        [
            summary,
            comparison_period_stats,
            benchmark_stats,
            ir_stats,
            regression_stats,
            recent_1y_stats,
            recent_2y_stats,
            compute_drawdown_recovery_stats(equity_curve),
            rolling_ir_summary,
        ]
    )
    print_summary(summary)
    write_summary_csv(out_dir / "summary.csv", summary)
    write_equity_csv(out_dir / "equity_curve.csv", equity_curve)
    write_equity_csv(out_dir / "benchmark_curve.csv", aligned_benchmark_curve)
    write_equity_csv(out_dir / "excess_equity_curve.csv", excess_equity_curve)
    write_equity_csv(out_dir / "excess_returns.csv", excess_returns)
    if args.save_rolling_ir_csv:
        write_equity_csv(out_dir / "rolling_information_ratio.csv", rolling_ir)
    target_weight_frame.to_csv(out_dir / "target_weights_full.csv", encoding="utf-8-sig")
    if args.show_plot:
        show_equity_plot(equity_curve, aligned_benchmark_curve, out_dir / args.plot_html)
    print(f"Resolved load mode: {resolved_load_mode}")
    print(f"Wrote vectorbt results to {out_dir}")


if __name__ == "__main__":
    main()
