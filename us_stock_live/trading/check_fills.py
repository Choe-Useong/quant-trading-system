#!/usr/bin/env python3
"""Fill check of submitted US orders, and the open-order list used before new orders."""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from live_common import order_fills
from live_common.state import read_json, write_json
from live_common.target_weights import _resolve_path
from us_stock_live.kis.client import KISClient, load_kis_config

# KIS inquire-ccnl prcs_stat_name for an order that is no longer working
# (filled, or ended by day-end expiry, cancel, or reject).
CLOSED_STATUS_NAMES = {"완료"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Query KIS overseas order/fill history for a saved execution report.")
    parser.add_argument("--execution-json", default="", help="Execution report JSON path.")
    parser.add_argument(
        "--exchange-code",
        default="",
        help="Optional exchange code override. Defaults to submitted order exchange codes, or NASD if unavailable.",
    )
    parser.add_argument("--start-date", default="", help="YYYYMMDD. Defaults to today.")
    parser.add_argument("--end-date", default="", help="YYYYMMDD. Defaults to start-date.")
    parser.add_argument(
        "--lookback-days", type=int, default=0, help="If start-date is omitted, query from today minus N days."
    )
    parser.add_argument("--symbol", default="%", help="Symbol filter. Default: all.")
    parser.add_argument("--fill-filter", choices=["00", "01", "02"], default="00", help="00 all, 01 filled, 02 open.")
    parser.add_argument("--side-filter", choices=["00", "01", "02"], default="00", help="00 all, 01 sell, 02 buy.")
    parser.add_argument("--sleep-seconds", type=float, default=1.2)
    parser.add_argument("--output-json", default="", help="Optional fill report path.")
    return parser


def _dedupe_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop rows repeated across exchange queries.

    KIS inquire-ccnl with OVRS_EXCG_CD=NASD also returns orders on other US exchanges,
    so an AMEX order comes back from both the NASD and AMEX queries. Only identical
    rows are dropped; distinct rows for the same order are kept.
    """
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for row in rows:
        key = json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def _exchange_codes_for_query(execution: dict[str, Any] | None, override: str) -> list[str]:
    override = str(override or "").strip().upper()
    if override:
        return [override]
    codes = sorted(
        {
            str(order.get("exchange_code") or "").strip().upper()
            for order in order_fills.submitted_orders(execution)
            if str(order.get("exchange_code") or "").strip()
        }
    )
    return codes or ["NASD"]


def _status_names(rows: list[dict[str, Any]]) -> set[str]:
    return {str(row.get("prcs_stat_name") or "").strip() for row in rows}


def _unfilled_state(matched_rows: list[dict[str, Any]], *, filled_qty: float | None, open_qty: float | None) -> str:
    """closed_unfilled or open for an order that is not fully filled."""
    ended = _status_names(matched_rows) <= CLOSED_STATUS_NAMES
    if filled_qty is not None and open_qty is not None and open_qty <= 0 and ended:
        return "closed_unfilled"
    return "open"


def _summarize_order_fill(rows: list[dict[str, Any]], order: dict[str, Any], *, fill_filter: str) -> dict[str, Any]:
    summary, matched_rows = order_fills.summarize_order_fill(
        rows, order, fill_filter=fill_filter, unfilled_state=_unfilled_state
    )
    summary["status_names"] = sorted(_status_names(matched_rows))
    summary["reject_reasons"] = sorted({str(row.get("rjct_rson_name") or "").strip() for row in matched_rows} - {""})
    return summary


def working_orders(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Orders that may still be working at the exchange (LIVE-002 open-order check).

    A day order that ended (filled, expired, cancelled or rejected) has no unfilled quantity left.
    """
    return [
        {**item, "status_name": str(row.get("prcs_stat_name") or "").strip()}
        for row in rows
        if (item := order_fills.working_order_summary(row)) is not None
    ]


def query_open_orders(
    client: KISClient,
    *,
    exchange_codes: list[str],
    sleep_seconds: float = 1.2,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read the account's recent orders and list those still working.

    The window is yesterday to today on the local (KST) clock, which holds the current US
    session's orders whether KIS dates them by local or US date. NASD is always queried, since
    it also returns orders of the other US exchanges. ``more_pages`` is true when any query
    reports further pages (tr_cont F or M).
    """
    now = now or datetime.now()
    start_date = (now - timedelta(days=1)).strftime("%Y%m%d")
    end_date = now.strftime("%Y%m%d")
    codes = sorted({"NASD", *(str(code).strip().upper() for code in exchange_codes if str(code).strip())})
    rows: list[dict[str, Any]] = []
    queries: list[dict[str, Any]] = []
    for index, exchange_code in enumerate(codes):
        if index:
            time.sleep(max(sleep_seconds, 0.0))
        headers: dict[str, str] = {}
        payload = client.overseas_order_history(
            start_date=start_date,
            end_date=end_date,
            symbol="%",
            exchange_code=exchange_code,
            fill_filter="00",
            sort_order="DS",
            response_headers=headers,
        )
        next_rows = order_fills.history_rows(payload)
        rows.extend(next_rows)
        tr_cont = str(headers.get("tr_cont") or "").strip().upper()
        queries.append({"exchange_code": exchange_code, "row_count": len(next_rows), "tr_cont": tr_cont})
    rows = _dedupe_rows(rows)
    return {
        "start_date": start_date,
        "end_date": end_date,
        "queries": queries,
        "row_count": len(rows),
        "more_pages": any(query["tr_cont"] in {"F", "M"} for query in queries),
        "working_orders": working_orders(rows),
    }


def main() -> int:
    args = build_parser().parse_args()
    execution = read_json(_resolve_path(args.execution_json)) if args.execution_json else None
    start_date, end_date = order_fills.query_dates(
        start_date=args.start_date, end_date=args.end_date, lookback_days=args.lookback_days
    )
    client = KISClient(load_kis_config())
    client.issue_access_token()
    exchange_codes = _exchange_codes_for_query(execution, args.exchange_code)
    all_rows: list[dict[str, Any]] = []
    query_results: list[dict[str, Any]] = []
    for index, exchange_code in enumerate(exchange_codes):
        if index:
            time.sleep(max(args.sleep_seconds, 0.0))
        payload = client.overseas_order_history(
            start_date=start_date,
            end_date=end_date,
            symbol=args.symbol,
            exchange_code=exchange_code,
            side_filter=args.side_filter,
            fill_filter=args.fill_filter,
            sort_order="DS",
        )
        next_rows = order_fills.history_rows(payload)
        all_rows.extend(next_rows)
        query_results.append({"exchange_code": exchange_code, "row_count": len(next_rows)})
    rows = _dedupe_rows(all_rows)
    report = order_fills.build_fill_report(
        type_prefix="stock_live",
        execution=execution,
        rows=rows,
        order_fill_status=[
            _summarize_order_fill(rows, order, fill_filter=args.fill_filter)
            for order in order_fills.submitted_orders(execution)
        ],
        start_date=start_date,
        end_date=end_date,
        query={
            "exchange_code": exchange_codes[0] if len(exchange_codes) == 1 else "MULTI",
            "exchange_codes": exchange_codes,
            "query_results": query_results,
            "symbol": args.symbol,
            "fill_filter": args.fill_filter,
            "duplicate_row_count": len(all_rows) - len(rows),
        },
    )
    if args.output_json:
        write_json(_resolve_path(args.output_json), report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
