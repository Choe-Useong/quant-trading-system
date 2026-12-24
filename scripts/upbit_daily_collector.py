#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib.upbit_collector import DEFAULT_BATCH_SIZE, DEFAULT_PAUSE_SECONDS, EXCHANGE_BASE_URLS
from lib.upbit_daily_v2 import collect


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download Upbit (or Bithumb) daily candles and save them as per-market CSV files."
    )
    parser.add_argument(
        "--exchange",
        choices=sorted(EXCHANGE_BASE_URLS),
        default="upbit",
        help="Exchange with the Upbit-style /v1 API. Bithumb daily candles start at 00:00 KST (15:00 UTC)",
    )
    parser.add_argument(
        "--quote",
        default="KRW",
        help="Quote currency prefix used to filter markets",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Maximum number of daily candles per market; omit to collect as far back as possible",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help="Maximum candles requested per API call",
    )
    parser.add_argument(
        "--pause-seconds",
        type=float,
        default=DEFAULT_PAUSE_SECONDS,
        help="Delay between API calls for one market",
    )
    parser.add_argument(
        "--exclude-warnings",
        action="store_true",
        help="Exclude markets currently marked with investment warnings",
    )
    parser.add_argument(
        "--markets",
        default="",
        help="Comma-separated subset of markets to download, for example KRW-BTC,KRW-ETH",
    )
    parser.add_argument(
        "--max-markets",
        type=int,
        default=None,
        help="Limit the number of markets after filtering",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Base output directory (default data/<exchange>)",
    )
    parser.add_argument(
        "--new-markets-only",
        action="store_true",
        help=(
            "Download only markets without a saved daily file holding at least one candle, with their full "
            "history; saved files are left as they are. A market with no candle yet gets no file and is "
            "retried on the next run. Files are always rewritten whole, so --days with a saved directory "
            "would replace each market's history and its first candle (the listing day)."
        ),
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    allowed = {market.strip().upper() for market in args.markets.split(",") if market.strip()} or None
    collect(
        args.exchange,
        Path(args.out_dir or f"data/{args.exchange}"),
        quote=args.quote,
        days=args.days,
        batch_size=args.batch_size,
        pause_seconds=args.pause_seconds,
        include_warnings=not args.exclude_warnings,
        markets_filter=allowed,
        max_markets=args.max_markets,
        new_markets_only=args.new_markets_only,
    )


if __name__ == "__main__":
    main()
