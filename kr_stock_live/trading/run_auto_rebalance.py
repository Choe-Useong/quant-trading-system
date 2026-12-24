#!/usr/bin/env python3
"""Scheduled rebalance of the KR stock/ETF account. The run itself is live_common/stock_runner.py."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from kr_stock_live.active_profile import resolve_profile_reference
from kr_stock_live.strategy.target_weights import DEFAULT_PROFILE_JSON
from kr_stock_live.trading.state import state_path_for_profile
from live_common.stock_runner import StockMarket, StockRunner

RUNNER = StockRunner(
    StockMarket(
        folder="kr_stock_live",
        type_prefix="kr_stock_live",
        currency="krw",
        default_min_order=10000.0,
        default_profile_json=DEFAULT_PROFILE_JSON,
        money=lambda value: f"{value:.0f}KRW",
        resolve_profile_reference=resolve_profile_reference,
        state_path_for_profile=state_path_for_profile,
        plan_buffer_flag="--limit-buffer-pct",
        order_style_option=True,
    )
)


if __name__ == "__main__":
    raise SystemExit(RUNNER.main())
