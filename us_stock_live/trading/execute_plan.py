#!/usr/bin/env python3
"""Submit or dry-run a saved US rebalance plan. The steps are in live_common/order_submission.py."""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from datetime import time as dtime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from live_common.order_submission import OrderMarket, submit_plan
from us_stock_live.kis.client import KISClient, load_kis_config
from us_stock_live.trading.check_fills import query_open_orders
from us_stock_live.trading.state import state_path_for_profile


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Submit or dry-run a saved stock-live rebalance plan.")
    parser.add_argument("--plan-json", required=True, help="Saved rebalance plan JSON path.")
    parser.add_argument("--state-json", default="", help="Optional state JSON path. Defaults by profile in plan.")
    parser.add_argument("--output-json", default="", help="Optional execution report path.")
    parser.add_argument("--execute", action="store_true", help="Actually submit orders to KIS. Omit for dry-run.")
    parser.add_argument("--confirm-live", action="store_true", help="Required with --execute when KIS_ENV=live.")
    parser.add_argument("--ignore-market-hours", action="store_true", help="Allow --execute outside US regular hours.")
    parser.add_argument(
        "--limit-buffer-pct", type=float, default=0.0, help="Buy raises and sell lowers limit by this percent."
    )
    parser.add_argument("--sleep-seconds", type=float, default=1.2, help="Delay between order submissions.")
    return parser


def _symbol_setting(profile: dict[str, Any], symbol: str) -> dict[str, Any]:
    return ((profile.get("kis") or {}).get("symbols") or {}).get(symbol.upper()) or {}


def _order_exchange(profile: dict[str, Any], symbol: str) -> str:
    kis = profile.get("kis") or {}
    default_exchange = str(kis.get("default_balance_exchange") or "AMEX")
    return str(_symbol_setting(profile, symbol).get("balance_exchange") or default_exchange)


def _regular_us_market_is_open(now: datetime | None = None) -> bool:
    now = now or datetime.now(ZoneInfo("America/New_York"))
    if now.weekday() >= 5:
        return False
    return dtime(9, 30) <= now.time() <= dtime(16, 0)


def _limit_price(row: dict[str, Any], *, buffer_pct: float) -> str:
    price = float(row["price_usd"])
    if row["action"] == "buy":
        price *= 1.0 + buffer_pct / 100.0
    elif row["action"] == "sell":
        price *= max(1.0 - buffer_pct / 100.0, 0.0)
    return f"{price:.2f}"


def _open_order_exchange_codes(profile: dict[str, Any], orders: list[dict[str, Any]]) -> list[str]:
    kis = profile.get("kis") or {}
    codes = {str(kis.get("default_balance_exchange") or "AMEX")}
    codes.update(str(setting.get("balance_exchange") or "") for setting in (kis.get("symbols") or {}).values())
    codes.update(_order_exchange(profile, str(row.get("symbol") or "")) for row in orders)
    return sorted(code for code in codes if code)


def main() -> int:
    args = build_parser().parse_args()

    def order_fields(profile: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        symbol = str(row["symbol"]).upper()
        return {
            "symbol": symbol,
            "side": str(row["action"]).lower(),
            "qty": int(row["order_qty"]),
            "exchange_code": _order_exchange(profile, symbol),
            "limit_price": _limit_price(row, buffer_pct=args.limit_buffer_pct),
        }

    market = OrderMarket(
        folder="us_stock_live",
        type_prefix="stock_live",
        currency="usd",
        outside_hours_reason="outside_us_regular_market_hours",
        market_is_open=_regular_us_market_is_open,
        load_config=lambda profile: load_kis_config(),
        make_client=KISClient,
        open_orders=lambda client, profile, orders: query_open_orders(
            client, exchange_codes=_open_order_exchange_codes(profile, orders), sleep_seconds=args.sleep_seconds
        ),
        order_fields=order_fields,
        send=lambda client, order: client.overseas_order(
            side=order["side"],
            symbol=order["symbol"],
            qty=order["qty"],
            limit_price=order["limit_price"],
            exchange_code=order["exchange_code"],
            order_division="00",
        ),
        state_path_for_profile=state_path_for_profile,
    )
    return submit_plan(market, args, settings={"limit_buffer_pct": args.limit_buffer_pct})


if __name__ == "__main__":
    raise SystemExit(main())
