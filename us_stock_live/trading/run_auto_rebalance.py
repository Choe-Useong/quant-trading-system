#!/usr/bin/env python3
"""Scheduled rebalance of the US stock/ETF account. The run itself is live_common/stock_runner.py."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from live_common.stock_runner import StockMarket, StockRunner
from us_stock_live.active_profile import clear_pending_switch, resolve_profile_reference
from us_stock_live.strategy.target_weights import DEFAULT_PROFILE_JSON
from us_stock_live.trading.state import state_path_for_profile

RUNNER = StockRunner(
    StockMarket(
        folder="us_stock_live",
        type_prefix="stock_live",
        currency="usd",
        default_min_order=50.0,
        default_profile_json=DEFAULT_PROFILE_JSON,
        money=lambda value: f"${value:.2f}",
        resolve_profile_reference=resolve_profile_reference,
        state_path_for_profile=state_path_for_profile,
        plan_buffer_flag="--buy-limit-buffer-pct",
        clear_pending_switch=clear_pending_switch,
    )
)


if __name__ == "__main__":
    raise SystemExit(RUNNER.main())
