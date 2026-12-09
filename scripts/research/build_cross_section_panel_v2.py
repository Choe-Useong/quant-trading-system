#!/usr/bin/env python3
"""Long cross-sectional research panel (features + forward labels) from a v2 wide cache.

Defaults reproduce the original panel: every bar, close-to-close labels ranked over every
market with a label, all features built at once. Row sampling, feature chunks, next-open
labels, the end cutoff and the rank scope reuse the IC study's helpers.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib.dataframes import read_wide_frame_from_cache
from lib.feature_graph_v2 import referenced_markets_for_feature_specs
from lib.features_v2 import build_feature_frames_from_cache
from lib.spec_io import load_feature_specs, load_universe_spec
from lib.universe_v2 import build_universe_mask_v2
from scripts.research.analyze_cross_section_features_v2 import (
    LABEL_STARTS,
    _parse_hours,
    _strings_in,
    cut_at_end,
    feature_closure,
    forward_label_frame,
    sample_positions,
    sample_step_bars,
)

LABEL_RANK_SCOPES = ("all", "base", "selected")
LABEL_FORMULAS = {
    "close": "price_column[t+h] / price_column[t] - 1",
    "next_open": "open_column[t+1+h] / open_column[t+1] - 1 (enter at the open after the signal row)",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Build a long cross-sectional research panel from a v2 wide source cache. "
            "The output is suitable for feature diagnostics, IC checks, and ML training."
        )
    )
    parser.add_argument("--source-cache-dir", required=True, help="Wide source cache directory")
    parser.add_argument("--feature-spec-json", required=True, help="v2 feature spec JSON path")
    parser.add_argument("--universe-spec-json", default="", help="Optional v2 universe spec JSON path")
    parser.add_argument("--price-column", default="trade_price", help="Price column used for forward labels")
    parser.add_argument(
        "--forward-horizons",
        default="6,12",
        help="Comma-separated forward label horizons in bars, e.g. 6,12,24",
    )
    parser.add_argument(
        "--market-columns",
        default="",
        help="Optional comma-separated markets to export. Defaults to universe allowed_markets or all cache columns.",
    )
    parser.add_argument("--max-markets", type=int, default=None, help="Optional market limit for smoke runs")
    parser.add_argument("--tail-rows", type=int, default=None, help="Optional tail rows for smoke runs")
    parser.add_argument(
        "--row-filter",
        choices=["none", "base", "selected"],
        default="base",
        help=(
            "Rows to keep in the long panel. 'base' uses base investable rows, "
            "'selected' uses final universe selection rows, and 'none' keeps all price rows."
        ),
    )
    parser.add_argument("--out-dir", required=True, help="Output directory")
    parser.add_argument("--label-start", choices=LABEL_STARTS, default="close",
                        help="close: price[t] -> price[t+h]. next_open: open[t+1] -> open[t+1+h] (backtest fill timing)")
    parser.add_argument("--open-column", default="opening_price", help="Open price column for --label-start next_open")
    parser.add_argument(
        "--label-rank-scope",
        choices=LABEL_RANK_SCOPES,
        default="all",
        help=(
            "Markets ranked for fwd_rank/fwd_rank_pct at each timestamp: 'all' ranks every market with a label "
            "(original), 'base'/'selected' rank only those universe rows (others get no rank)"
        ),
    )
    parser.add_argument("--sample-every", type=int, default=1, help="Keep every Nth bar from the first row (1 = every bar)")
    parser.add_argument("--sample-hours", default="",
                        help="Comma-separated UTC hours; keep only bars starting exactly on these hours (e.g. 0)")
    parser.add_argument("--feature-chunk-size", type=int, default=0,
                        help="Build this many features (plus dependencies) at a time (0 = all at once)")
    parser.add_argument("--end-timestamp", default="",
                        help="Optional last bar (inclusive). Later bars are dropped before labels are built, "
                             "so labels that need a later price are missing")
    return parser


def _parse_markets(value: str) -> list[str] | None:
    if not value.strip():
        return None
    markets = sorted({item.strip().upper() for item in value.split(",") if item.strip()})
    return markets or None


def _parse_horizons(value: str) -> list[int]:
    horizons: list[int] = []
    for item in value.split(","):
        text = item.strip()
        if not text:
            continue
        horizon = int(text)
        if horizon <= 0:
            raise ValueError("forward horizons must be positive integers")
        horizons.append(horizon)
    if not horizons:
        raise ValueError("at least one forward horizon is required")
    return sorted(dict.fromkeys(horizons))


def _read_warning_frame(
    source_cache_dir: Path,
    *,
    market_columns: Sequence[str] | None,
    max_markets: int | None,
    require_warning: bool,
) -> pd.DataFrame:
    path = source_cache_dir / "market_warning.parquet"
    if not path.exists():
        if require_warning:
            raise FileNotFoundError(f"market_warning.parquet is required by universe spec: {path}")
        return pd.DataFrame()
    requested_columns = None
    if market_columns is not None:
        requested_columns = sorted({str(column).upper() for column in market_columns})
    try:
        frame = pd.read_parquet(path, columns=requested_columns)
    except Exception:
        frame = pd.read_parquet(path)
        if requested_columns is not None:
            frame = frame.reindex(columns=requested_columns)
    frame.index = pd.to_datetime(frame.index, utc=False)
    frame = frame.sort_index().sort_index(axis=1)
    if requested_columns is not None:
        frame = frame.reindex(columns=requested_columns)
    elif max_markets is not None:
        frame = frame.reindex(columns=sorted(frame.columns)[:max_markets])
    return frame


def _resolve_output_markets(
    explicit_markets: list[str] | None,
    universe_spec,
) -> list[str] | None:
    if explicit_markets is not None:
        return explicit_markets
    if universe_spec is not None and universe_spec.allowed_markets:
        return sorted(str(market).upper() for market in universe_spec.allowed_markets)
    return None


def _resolve_required_markets(
    output_markets: list[str] | None,
    feature_specs,
) -> list[str] | None:
    referenced_markets = referenced_markets_for_feature_specs(feature_specs)
    if output_markets is None:
        return None
    return sorted(set(output_markets) | set(referenced_markets))


def _stack_frame(frame: pd.DataFrame, name: str, *, index: pd.Index, columns: pd.Index) -> pd.Series:
    aligned = frame.reindex(index=index, columns=columns)
    series = aligned.stack(future_stack=True).rename(name)
    series.index = series.index.set_names(["timestamp", "market"])
    return series


def _future_rank_frame(forward_return: pd.DataFrame) -> pd.DataFrame:
    return forward_return.rank(axis=1, method="first", ascending=False)


def _future_rank_pct_frame(forward_rank: pd.DataFrame, forward_return: pd.DataFrame) -> pd.DataFrame:
    counts = forward_return.notna().sum(axis=1).astype(float)
    denom = counts.sub(1.0).replace(0.0, np.nan)
    pct = 1.0 - forward_rank.sub(1.0).div(denom, axis=0)
    single_mask = counts.eq(1.0)
    if bool(single_mask.any()):
        pct.loc[single_mask, :] = forward_rank.loc[single_mask, :].where(
            forward_rank.loc[single_mask, :].isna(),
            1.0,
        )
    return pct.where(forward_return.notna())


def _build_row_mask(
    row_filter: str,
    price_frame: pd.DataFrame,
    base_eligible: pd.DataFrame,
    selected: pd.DataFrame,
) -> pd.DataFrame:
    if row_filter == "none":
        return price_frame.notna()
    if row_filter == "selected":
        return selected.fillna(False).astype(bool)
    return base_eligible.fillna(False).astype(bool)


def _missing_summary(panel: pd.DataFrame, feature_columns: list[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    denominator = float(len(panel.index))
    if denominator <= 0.0:
        return rows
    for column in feature_columns:
        if column not in panel.columns:
            continue
        missing_count = int(panel[column].isna().sum())
        rows.append(
            {
                "column": column,
                "missing_count": missing_count,
                "missing_ratio": missing_count / denominator,
            }
        )
    return sorted(rows, key=lambda item: item["missing_ratio"], reverse=True)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source_cache_dir = Path(args.source_cache_dir)
    feature_spec_json = Path(args.feature_spec_json)
    universe_spec_json = Path(args.universe_spec_json) if args.universe_spec_json else None
    out_dir = Path(args.out_dir)
    sample_hours = _parse_hours(args.sample_hours)
    if args.feature_chunk_size < 0:
        raise SystemExit("--feature-chunk-size must be >= 0")
    out_dir.mkdir(parents=True, exist_ok=True)

    feature_specs = load_feature_specs(feature_spec_json)
    universe_spec = load_universe_spec(universe_spec_json) if universe_spec_json is not None else None
    explicit_markets = _parse_markets(args.market_columns)
    output_markets = _resolve_output_markets(explicit_markets, universe_spec)
    required_markets = _resolve_required_markets(output_markets, feature_specs)
    horizons = _parse_horizons(args.forward_horizons)
    feature_columns = [spec.resolved_column_name() for spec in feature_specs]

    def build_frames(specs) -> dict[str, pd.DataFrame]:
        return build_feature_frames_from_cache(
            source_cache_dir,
            specs,
            market_columns=required_markets,
            output_market_columns=output_markets,
            max_markets=None if required_markets is not None else args.max_markets,
            tail_rows=args.tail_rows,
        )

    def read_price(column: str) -> pd.DataFrame:
        return read_wide_frame_from_cache(
            source_cache_dir,
            column,
            market_columns=output_markets,
            max_markets=None if output_markets is not None else args.max_markets,
            tail_rows=args.tail_rows,
        )

    # Chunk size 0 keeps the original flow: every spec is built once and shared.
    shared_frames = build_frames(feature_specs) if args.feature_chunk_size == 0 else None
    if shared_frames is not None and not shared_frames:
        raise SystemExit("feature spec produced no feature frames")

    price_frame = read_price(args.price_column)
    if price_frame.empty:
        raise SystemExit(f"price frame is empty: {args.price_column}")
    price_frame = cut_at_end(price_frame.sort_index().sort_index(axis=1), args.end_timestamp)
    if price_frame.empty:
        raise SystemExit(f"no rows at or before --end-timestamp {args.end_timestamp}")
    open_frame = None
    if args.label_start == "next_open":
        open_frame = read_price(args.open_column)
        if open_frame.empty:
            raise SystemExit(f"open price frame is empty: {args.open_column}")
        open_frame = open_frame.sort_index().sort_index(axis=1).reindex(
            index=price_frame.index, columns=price_frame.columns)

    def align(frames: dict[str, pd.DataFrame]) -> None:
        for column in feature_columns:
            if column in frames:
                frames[column] = frames[column].reindex(index=price_frame.index, columns=price_frame.columns)
        frames[args.price_column] = price_frame

    if shared_frames is not None:
        align(shared_frames)

    if universe_spec is not None:
        if shared_frames is not None:
            universe_frames = shared_frames
        else:
            referenced = set(_strings_in(universe_spec)) & set(feature_columns)
            universe_frames = build_frames(feature_closure(feature_specs, referenced))
            align(universe_frames)
        warning_frame = _read_warning_frame(
            source_cache_dir,
            market_columns=required_markets,
            max_markets=None if required_markets is not None else args.max_markets,
            require_warning=bool(universe_spec.exclude_warnings),
        )
        warning_frame = warning_frame.reindex(index=price_frame.index)
        universe_result = build_universe_mask_v2(universe_frames, warning_frame, universe_spec)
        base_eligible = universe_result.base_eligible_mask.reindex(index=price_frame.index, columns=price_frame.columns)
        selected = universe_result.selection_mask.reindex(index=price_frame.index, columns=price_frame.columns)
        del universe_frames, universe_result
    else:
        base_eligible = price_frame.notna()
        selected = base_eligible.copy()

    positions = sample_positions(price_frame.index, every=int(args.sample_every), hours=sample_hours)
    if not len(positions):
        raise SystemExit("sampling selected no rows")
    sample_all = len(positions) == len(price_frame.index)
    stack_index = price_frame.index if sample_all else price_frame.index[positions]

    def sample(frame: pd.DataFrame) -> pd.DataFrame:
        return frame if sample_all else frame.iloc[positions]

    def stack(frame: pd.DataFrame, name: str) -> pd.Series:
        return _stack_frame(sample(frame), name, index=stack_index, columns=price_frame.columns)

    row_mask = sample(_build_row_mask(args.row_filter, price_frame, base_eligible, selected))
    row_index = row_mask.stack(future_stack=True)
    row_index.index = row_index.index.set_names(["timestamp", "market"])
    row_index = row_index[row_index.astype(bool)].index

    panel = pd.DataFrame(index=row_index)
    panel["base_eligible"] = stack(base_eligible.astype(float), "base_eligible").reindex(row_index).fillna(0.0).astype(bool)
    panel["selected"] = stack(selected.astype(float), "selected").reindex(row_index).fillna(0.0).astype(bool)

    chunk_size = args.feature_chunk_size or max(1, len(feature_columns))
    chunks = [feature_columns[start:start + chunk_size] for start in range(0, len(feature_columns), chunk_size)]
    for chunk_number, chunk in enumerate(chunks, start=1):
        if shared_frames is not None:
            frames = shared_frames
        else:
            closure = feature_closure(feature_specs, chunk)
            print(f"chunk {chunk_number}/{len(chunks)}: {len(chunk)} features, {len(closure)} specs built", flush=True)
            frames = build_frames(closure)
            align(frames)
        for column in chunk:
            panel[column] = stack(frames[column], column).reindex(row_index)
        del frames

    rank_mask = None
    if args.label_rank_scope != "all":
        scope_frame = base_eligible if args.label_rank_scope == "base" else selected
        rank_mask = sample(scope_frame.fillna(False).astype(bool))
    label_columns: list[str] = []
    for horizon in horizons:
        fwd_return = sample(forward_label_frame(price_frame, open_frame, horizon, args.label_start))
        ranked_return = fwd_return if rank_mask is None else fwd_return.where(rank_mask)
        fwd_rank = _future_rank_frame(ranked_return)
        fwd_rank_pct = _future_rank_pct_frame(fwd_rank, ranked_return)
        for name, frame in (
            (f"fwd_return_{horizon}", fwd_return),
            (f"fwd_rank_{horizon}", fwd_rank),
            (f"fwd_rank_pct_{horizon}", fwd_rank_pct),
        ):
            panel[name] = _stack_frame(frame, name, index=stack_index, columns=price_frame.columns).reindex(row_index)
            label_columns.append(name)

    panel = panel.reset_index()
    panel_path = out_dir / "panel.parquet"
    panel.to_parquet(panel_path, index=False)

    if len(price_frame.index) > 0:
        start_timestamp = str(price_frame.index.min())
        end_timestamp = str(price_frame.index.max())
    else:
        start_timestamp = ""
        end_timestamp = ""

    summary = {
        "source_cache_dir": str(source_cache_dir),
        "feature_spec_json": str(feature_spec_json),
        "universe_spec_json": str(universe_spec_json) if universe_spec_json is not None else "",
        "price_column": str(args.price_column),
        "forward_horizons": horizons,
        "row_filter": str(args.row_filter),
        "rows": int(len(panel.index)),
        "timestamps": int(price_frame.shape[0]),
        "markets": int(price_frame.shape[1]),
        "start_timestamp": start_timestamp,
        "end_timestamp": end_timestamp,
        "feature_columns": feature_columns,
        "label_columns": label_columns,
        "base_eligible_rows": int(base_eligible.fillna(False).astype(bool).sum().sum()),
        "selected_rows": int(selected.fillna(False).astype(bool).sum().sum()),
        "missing_summary": _missing_summary(panel, feature_columns + label_columns),
        "label_start": args.label_start,
        "label_formula": LABEL_FORMULAS[args.label_start],
        "open_column": args.open_column if args.label_start == "next_open" else "",
        "label_rank_scope": args.label_rank_scope,
        "end_cutoff": str(args.end_timestamp),
        "sample_every": int(args.sample_every),
        "sample_hours_utc": sample_hours,
        "sampled_timestamps": len(positions),
        "sample_step_bars": sample_step_bars(positions),
        "feature_chunk_size": int(args.feature_chunk_size),
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Wrote panel to {panel_path}")
    print(f"Rows: {summary['rows']}")
    print(f"Markets: {summary['markets']}")
    print(f"Range: {summary['start_timestamp']} -> {summary['end_timestamp']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
