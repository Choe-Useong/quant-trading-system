#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib.dataframes import write_wide_frame
from lib.candidate_targets_v2 import _read_warning_frame
from lib.feature_graph_v2 import referenced_markets_for_feature_specs
from lib.features_v2 import build_feature_frames_from_cache
from lib.market_scores_v2 import build_market_score_frame, required_markets_for_market_score_spec
from lib.spec_io import load_feature_specs, load_market_score_spec, load_universe_spec, load_weight_spec
from lib.universe_v2 import build_universe_mask_v2, validate_holding_selection_config
from lib.weights_v2 import build_weight_frame_v2, is_change_only_weight_output, to_change_only_target_frame
from lib.backtest_engine_v2 import DEFAULT_ARTIFACT_FORMAT
from lib.backtest_engine_v2 import apply_observed_universe_policy_v2, funding_usage_starts_v2
from lib.backtest_run_v2 import (
    RunSettings, add_analysis_rows, load_separate_benchmark_prices, run_and_summarize, save_run_artifacts,
)
from lib.performance_v2 import (
    load_price_frame,
    print_summary,
    trim_frames_to_first_weight,
)
from lib.storage import limit_research_memory


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run frame-native v2 cross-sectional backtest from wide source cache."
    )
    parser.add_argument("--candle-dir", required=True, help="Raw candle dir for fallback/timeframe metadata")
    parser.add_argument("--source-cache-dir", required=True, help="Wide source cache directory")
    parser.add_argument(
        "--benchmark-source-cache-dir",
        default="",
        help="Optional wide source cache used only for a single-market benchmark",
    )
    parser.add_argument("--feature-spec-json", required=True, help="Feature spec JSON path")
    parser.add_argument("--market-scores-spec-json", default="", help="Optional market score spec JSON path")
    parser.add_argument("--universe-spec-json", required=True, help="Universe spec JSON path")
    parser.add_argument("--weight-spec-json", required=True, help="Weight spec JSON path")
    parser.add_argument("--portfolio-dir", required=True, help="Output directory for v2 weight files")
    parser.add_argument("--backtest-out-dir", required=True, help="Output directory for vectorbt backtest files")
    parser.add_argument("--artifact-format", choices=["csv", "parquet"], default=DEFAULT_ARTIFACT_FORMAT,
                        help="Equity/account output format (default: parquet); Parquet uses lossless Zstd compression")
    parser.add_argument("--fees", type=float, default=0.0, help="Per-order proportional fees")
    parser.add_argument("--slippage", type=float, default=0.0, help="Per-order proportional slippage")
    parser.add_argument("--init-cash", type=float, default=1_000_000.0, help="Starting account equity")
    parser.add_argument("--engine", choices=["vectorbt", "freqtrade", "numba_futures"], default="vectorbt", help="v2 execution engine")
    parser.add_argument("--freqtrade-spec-json", default="", help="Optional JSON containing freqtrade adapter settings")
    parser.add_argument("--numba-futures-spec-json", default="", help="JSON containing explicit numba_futures contract and execution settings")
    parser.add_argument("--timeframe", default=None, help="daily or minutes such as 60m; defaults to candle-dir inference")
    parser.add_argument(
        "--periods-per-year",
        type=int,
        default=None,
        help="Annualization periods per year; omitted means infer from timeframe",
    )
    parser.add_argument("--benchmark-market", default="KRW-BTC", help="Benchmark market for vectorbt summary")
    parser.add_argument(
        "--benchmark-price-column",
        default="",
        help="Optional source column for single_market benchmark prices. Defaults to --execution-price-column.",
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
        help="Optional JSON object of fixed weights for portfolio_group_rebalance benchmark",
    )
    parser.add_argument(
        "--factor-regression-json",
        default="",
        help=(
            'Optional multi-factor regression of the strategy, e.g. {"file": "data/factors/kr_stock/factor_returns_daily.csv", '
            '"columns": ["MKT", "SMB", "HML", "UMD"], "frequency": "M"}. Omitted means no factor columns.'
        ),
    )
    parser.add_argument(
        "--risk-free-rate-json",
        default="",
        help=(
            "Optional risk-free rate for Sharpe, Sortino, modified Sharpe and Jensen alpha: "
            '{"annual_pct": 3.0} or {"file": "data/macro/risk_free_rates_wide.csv", "column": "KR_CD91"}. '
            "Omitted means 0."
        ),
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
        "--execution-price-column",
        default="trade_price",
        help="Execution price column for portfolio fills (e.g. trade_price, opening_price)",
    )
    parser.add_argument(
        "--trim-start-mode",
        choices=["first_weight", "none"],
        default="none",
        help="Trim the simulation start to the first timestamp with non-zero target weights; default is none",
    )
    parser.add_argument("--max-markets", type=int, default=None, help="Optional market limit for smoke runs")
    parser.add_argument("--tail-hours", type=int, default=None, help="Optional tail length for smoke runs")
    parser.add_argument(
        "--save-weights-parquet",
        action="store_true",
        help="Save weights_v2.parquet for inspection; disabled by default to reduce I/O",
    )
    parser.add_argument(
        "--save-target-weights-full",
        action="store_true",
        help="Write target_weights_full.csv; disabled by default to reduce output size",
    )
    parser.add_argument(
        "--save-excess-returns-csv",
        action="store_true",
        help="Write excess_returns in --artifact-format; disabled by default to reduce output size",
    )
    parser.add_argument(
        "--save-rolling-ir-csv",
        action="store_true",
        help="Write rolling_information_ratio in --artifact-format; disabled by default to reduce output size",
    )
    return parser


def _resolve_required_feature_markets(feature_specs, universe_spec, market_score_spec=None) -> list[str] | None:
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


def _resolve_output_feature_markets(universe_spec) -> list[str] | None:
    if not universe_spec.allowed_markets:
        return None
    return sorted(str(market).upper() for market in universe_spec.allowed_markets)


def _optional_json(text: str):
    return json.loads(text) if text else None


def main() -> None:
    args = build_parser().parse_args()
    source_cache_dir = Path(args.source_cache_dir)
    portfolio_dir = Path(args.portfolio_dir)
    out_dir = Path(args.backtest_out_dir)
    portfolio_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    backtest_payload = {
        "engine": args.engine,
        "freqtrade": json.loads(Path(args.freqtrade_spec_json).read_text(encoding="utf-8-sig")) if args.freqtrade_spec_json else {},
        "numba_futures": json.loads(Path(args.numba_futures_spec_json).read_text(encoding="utf-8-sig")) if args.numba_futures_spec_json else {},
    }

    feature_specs = load_feature_specs(Path(args.feature_spec_json))
    market_score_spec = load_market_score_spec(Path(args.market_scores_spec_json)) if args.market_scores_spec_json else None
    universe_spec = load_universe_spec(Path(args.universe_spec_json))
    weight_spec = load_weight_spec(Path(args.weight_spec_json))
    validate_holding_selection_config(universe_spec, weight_spec, backtest_payload)
    required_feature_markets = _resolve_required_feature_markets(feature_specs, universe_spec, market_score_spec)
    output_feature_markets = _resolve_output_feature_markets(universe_spec)
    effective_max_markets = None if required_feature_markets is not None else args.max_markets

    feature_frames = build_feature_frames_from_cache(
        source_cache_dir,
        feature_specs,
        market_columns=required_feature_markets,
        output_market_columns=output_feature_markets,
        max_markets=effective_max_markets,
        tail_rows=args.tail_hours,
        data_usage_starts=funding_usage_starts_v2(source_cache_dir, backtest_payload),
    )
    if market_score_spec is not None:
        feature_frames[market_score_spec.output_column] = build_market_score_frame(feature_frames, market_score_spec)
    warning_frame = _read_warning_frame(
        source_cache_dir,
        market_columns=required_feature_markets,
        max_markets=effective_max_markets,
        require_warning=bool(universe_spec.exclude_warnings),
    )
    reference_index = next(iter(feature_frames.values())).index if feature_frames else warning_frame.index
    warning_frame = warning_frame.reindex(index=reference_index)
    universe_spec, data_exclusions = apply_observed_universe_policy_v2(
        source_cache_dir, reference_index, next(iter(feature_frames.values())).columns, universe_spec, backtest_payload,
        required_markets=[weight_spec.hedge.market] if weight_spec.hedge is not None else ())

    universe_result = build_universe_mask_v2(feature_frames, warning_frame, universe_spec)
    weight_frame = build_weight_frame_v2(universe_result.selection_mask, weight_spec, feature_frames,
                                       base_eligible_mask=universe_result.base_eligible_mask)
    change_only_weights = is_change_only_weight_output(weight_spec)
    if change_only_weights:
        weight_frame = weight_frame.ffill().fillna(0.0)

    if args.save_weights_parquet:
        weights_path = portfolio_dir / "weights_v2.parquet"
        write_wide_frame(weights_path, weight_frame)

    settings = RunSettings.from_payload(
        {
            "price_column": args.execution_price_column,
            "init_cash": args.init_cash,
            "fees": args.fees,
            "slippage": args.slippage,
            "timeframe": args.timeframe,
            "periods_per_year": args.periods_per_year,
            "benchmark_market": args.benchmark_market,
            "benchmark_mode": args.benchmark_mode,
            "benchmark_price_column": args.benchmark_price_column,
            "benchmark_source_cache_dir": args.benchmark_source_cache_dir,
            "benchmark_fixed_weights": _optional_json(args.benchmark_fixed_weights_json),
            "benchmark_rebalance_frequency": args.benchmark_rebalance_frequency,
            "benchmark_listed_normalize": args.benchmark_listed_normalize,
            "risk_free_rate": _optional_json(args.risk_free_rate_json),
            "factor_regression": _optional_json(args.factor_regression_json),
        },
        Path(args.candle_dir),
        source_cache_dir,
    )
    price_market_columns = None
    if required_feature_markets is not None:
        price_market_set = set(required_feature_markets)
        if weight_spec.hedge is not None:
            price_market_set.update(weight_frame.columns)
        if settings.benchmark_uses_strategy_prices:
            price_market_set.add(settings.benchmark_market)
        price_market_columns = sorted(price_market_set)
    price_frame = load_price_frame(
        Path(args.candle_dir),
        args.execution_price_column,
        load_mode="wide",
        source_cache_dir=source_cache_dir,
        market_columns=price_market_columns,
    )
    benchmark_price_frame = load_separate_benchmark_prices(settings)
    price_frame, weight_frame, trimmed_start_timestamp = trim_frames_to_first_weight(
        price_frame,
        weight_frame,
        mode=args.trim_start_mode,
    )
    if change_only_weights:
        weight_frame = to_change_only_target_frame(weight_frame, scope=weight_spec.change_only_scope)

    run = run_and_summarize(
        settings, backtest_payload, price_frame, weight_frame, benchmark_price_frame,
        feature_frames=feature_frames, data_exclusions=data_exclusions,
        trim_start_mode=args.trim_start_mode, trimmed_start_timestamp=trimmed_start_timestamp,
        rolling_ir=True,
    )
    run.summary.loc["Execution Price Column"] = args.execution_price_column
    add_analysis_rows(run, out_dir, settings.init_cash, args.artifact_format)
    print_summary(run.summary)
    save_run_artifacts(run, out_dir, args.artifact_format,
                       excess_returns=args.save_excess_returns_csv, rolling_ir=args.save_rolling_ir_csv)
    if args.save_target_weights_full:
        weight_frame.to_csv(out_dir / "target_weights_full.csv", encoding="utf-8-sig")

    print("Resolved load mode: wide")
    print(f"Wrote {args.engine} results to {out_dir}")


if __name__ == "__main__":
    limit_research_memory()
    main()
