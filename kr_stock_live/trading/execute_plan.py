#!/usr/bin/env python3
"""Submit or dry-run a saved KR rebalance plan. The steps are in live_common/order_submission.py."""
from __future__ import annotations

import argparse
import math
import sys
from datetime import datetime
from datetime import time as dtime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from kr_stock_live.kis.client import KRKISClient, load_kr_kis_config
from kr_stock_live.trading.check_fills import query_open_orders
from kr_stock_live.trading.state import state_path_for_profile
from live_common.order_submission import OrderMarket, submit_plan


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Submit or dry-run a saved Korean-stock/ETF rebalance plan.")
    parser.add_argument("--plan-json", required=True, help="Saved rebalance plan JSON path.")
    parser.add_argument("--state-json", default="", help="Optional state JSON path. Defaults by profile in plan.")
    parser.add_argument("--output-json", default="", help="Optional execution report path.")
    parser.add_argument("--execute", action="store_true", help="Actually submit orders to KIS. Omit for dry-run.")
    parser.add_argument("--confirm-live", action="store_true", help="Required with --execute when KIS_ENV=live.")
    parser.add_argument("--ignore-market-hours", action="store_true", help="Allow --execute outside KRX regular hours.")
    parser.add_argument("--order-style", choices=["limit", "market"], default="limit")
    parser.add_argument(
        "--limit-buffer-pct", type=float, default=0.0, help="Buy raises and sell lowers limit by this percent."
    )
    parser.add_argument("--sleep-seconds", type=float, default=1.2, help="Delay between order submissions.")
    return parser


def _regular_krx_market_is_open(now: datetime | None = None) -> bool:
    now = now or datetime.now(ZoneInfo("Asia/Seoul"))
    if now.weekday() >= 5:
        return False
    return dtime(9, 0) <= now.time() <= dtime(15, 30)


def _to_int(value: object, default: int = 1) -> int:
    try:
        text = str(value).replace(",", "").strip()
        return int(float(text)) if text else default
    except (TypeError, ValueError):
        return default


def _round_price_to_tick(price: float, tick_unit: int, *, direction: str) -> int:
    tick = max(int(tick_unit), 1)
    if price <= 0:
        return tick
    if direction == "down":
        return max(int(math.floor(price / tick) * tick), tick)
    return max(int(math.ceil(price / tick) * tick), tick)


def _order_price(row: dict[str, Any], *, order_style: str, buffer_pct: float) -> tuple[str, str]:
    if order_style == "market":
        return "01", "0"
    price = float(row["price_krw"])
    tick_unit = _to_int(row.get("price_tick_unit"), 1)
    if row["action"] == "buy":
        price *= 1.0 + buffer_pct / 100.0
        return "00", str(_round_price_to_tick(price, tick_unit, direction="up"))
    elif row["action"] == "sell":
        price *= max(1.0 - buffer_pct / 100.0, 0.0)
        return "00", str(_round_price_to_tick(price, tick_unit, direction="down"))
    return "00", str(_round_price_to_tick(price, tick_unit, direction="up"))


def main() -> int:
    args = build_parser().parse_args()

    def order_fields(profile: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        order_division, order_price = _order_price(row, order_style=args.order_style, buffer_pct=args.limit_buffer_pct)
        return {
            "symbol": str(row["symbol"]).strip(),
            "side": str(row["action"]).lower(),
            "qty": int(row["order_qty"]),
            "order_division": order_division,
            "order_price": order_price,
        }

    market = OrderMarket(
        folder="kr_stock_live",
        type_prefix="kr_stock_live",
        currency="krw",
        outside_hours_reason="outside_krx_regular_market_hours",
        market_is_open=_regular_krx_market_is_open,
        load_config=lambda profile: load_kr_kis_config(
            account_profile=str((profile.get("kis") or {}).get("account_profile") or "default")
        ),
        make_client=KRKISClient,
        open_orders=lambda client, profile, orders: query_open_orders(client),
        order_fields=order_fields,
        send=lambda client, order: client.domestic_order(
            side=order["side"],
            symbol=order["symbol"],
            qty=order["qty"],
            price=order["order_price"],
            order_division=order["order_division"],
        ),
        state_path_for_profile=state_path_for_profile,
    )
    return submit_plan(
        market, args, settings={"order_style": args.order_style, "limit_buffer_pct": args.limit_buffer_pct}
    )


if __name__ == "__main__":
    raise SystemExit(main())
