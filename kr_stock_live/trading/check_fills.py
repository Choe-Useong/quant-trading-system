#!/usr/bin/env python3
"""Fill check of submitted KR orders, and the open-order list used before new orders."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from kr_stock_live.kis.client import KRKISClient, load_kr_kis_config
from live_common import order_fills
from live_common.state import read_json, write_json
from live_common.target_weights import _resolve_path

CANCELLED_QTY_KEYS = ["cncl_cfrm_qty", "CNCL_CFRM_QTY"]
REJECTED_QTY_KEYS = ["rjct_qty", "RJCT_QTY"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Query KIS domestic order/fill history for a saved execution report.")
    parser.add_argument("--execution-json", default="", help="Execution report JSON path.")
    parser.add_argument("--account-profile", default="", help="Override account profile suffix.")
    parser.add_argument("--start-date", default="", help="YYYYMMDD. Defaults to today.")
    parser.add_argument("--end-date", default="", help="YYYYMMDD. Defaults to start-date.")
    parser.add_argument(
        "--lookback-days", type=int, default=0, help="If start-date is omitted, query from today minus N days."
    )
    parser.add_argument("--symbol", default="", help="Symbol filter. Default: all.")
    parser.add_argument("--fill-filter", choices=["00", "01", "02"], default="00", help="00 all, 01 filled, 02 open.")
    parser.add_argument("--side-filter", choices=["00", "01", "02"], default="00", help="00 all, 01 sell, 02 buy.")
    parser.add_argument("--sleep-seconds", type=float, default=1.2)
    parser.add_argument("--output-json", default="", help="Optional fill report path.")
    return parser


def _unfilled_state(
    matched_rows: list[dict[str, Any]], *, filled_qty: float | None, open_qty: float | None, today: str
) -> str:
    """closed_unfilled or open for an order that is not fully filled.

    Regular-session domestic orders are day orders, so an order dated before today has
    ended at the exchange. On the order date, an order counts as ended only when nothing
    remains and a cancel/reject quantity is reported.
    """
    if filled_qty is None:
        return "open"
    order_dates = {order_fills.order_date(row) for row in matched_rows}
    if "" not in order_dates and max(order_dates) < today:
        return "closed_unfilled"
    cancel_or_reject = sum(
        (order_fills.first_number(row, CANCELLED_QTY_KEYS) or 0.0)
        + (order_fills.first_number(row, REJECTED_QTY_KEYS) or 0.0)
        for row in matched_rows
    )
    if open_qty is not None and open_qty <= 0 and cancel_or_reject > 0:
        return "closed_unfilled"
    return "open"


def _summarize_order_fill(
    rows: list[dict[str, Any]], order: dict[str, Any], *, fill_filter: str, today: str | None = None
) -> dict[str, Any]:
    today = today or order_fills.today_yyyymmdd()
    summary, matched_rows = order_fills.summarize_order_fill(
        rows, order, fill_filter=fill_filter,
        unfilled_state=lambda matched, **quantities: _unfilled_state(matched, today=today, **quantities),
    )
    summary["order_dates"] = sorted({order_fills.order_date(row) for row in matched_rows})
    return summary


def working_orders(rows: list[dict[str, Any]], *, today: str) -> list[dict[str, Any]]:
    """Orders that may still be working at the exchange (LIVE-002 open-order check).

    Regular-session domestic orders are day orders, so only today's orders can work; a row without
    a date is kept.
    """
    current = [row for row in rows if order_fills.order_date(row) in {"", today}]
    return [item for row in current if (item := order_fills.working_order_summary(row)) is not None]


def query_open_orders(client: KRKISClient, *, today: str | None = None) -> dict[str, Any]:
    """Read today's orders of the account and list those still working.

    ``more_pages`` is true when KIS reports further pages (tr_cont F or M); the rows read
    are then incomplete and the caller must not treat the account as clear.
    """
    today = today or order_fills.today_yyyymmdd()
    headers: dict[str, str] = {}
    payload = client.domestic_order_history(start_date=today, end_date=today, fill_filter="00", response_headers=headers)
    rows = order_fills.history_rows(payload)
    tr_cont = str(headers.get("tr_cont") or "").strip().upper()
    return {
        "start_date": today,
        "end_date": today,
        "row_count": len(rows),
        "tr_cont": tr_cont,
        "more_pages": tr_cont in {"F", "M"},
        "working_orders": working_orders(rows, today=today),
    }


def _account_profile_from_execution(execution: dict[str, Any] | None, explicit: str) -> str:
    profile_json = (execution or {}).get("profile_json")
    if explicit or not profile_json:
        return explicit or "default"
    profile = read_json(_resolve_path(profile_json))
    return str((profile.get("kis") or {}).get("account_profile") or "default")


def main() -> int:
    args = build_parser().parse_args()
    execution = read_json(_resolve_path(args.execution_json)) if args.execution_json else None
    start_date, end_date = order_fills.query_dates(
        start_date=args.start_date, end_date=args.end_date, lookback_days=args.lookback_days
    )
    account_profile = _account_profile_from_execution(execution, args.account_profile)
    client = KRKISClient(load_kr_kis_config(account_profile=account_profile))
    client.issue_access_token()
    time.sleep(max(args.sleep_seconds, 0.0))
    payload = client.domestic_order_history(
        start_date=start_date,
        end_date=end_date,
        symbol=args.symbol,
        side_filter=args.side_filter,
        fill_filter=args.fill_filter,
    )
    rows = order_fills.history_rows(payload)
    report = order_fills.build_fill_report(
        type_prefix="kr_stock_live",
        execution=execution,
        rows=rows,
        order_fill_status=[
            _summarize_order_fill(rows, order, fill_filter=args.fill_filter)
            for order in order_fills.submitted_orders(execution)
        ],
        start_date=start_date,
        end_date=end_date,
        query={"account_profile": account_profile, "symbol": args.symbol, "fill_filter": args.fill_filter},
    )
    if args.output_json:
        write_json(_resolve_path(args.output_json), report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
