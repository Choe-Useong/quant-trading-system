#!/usr/bin/env python3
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

from us_stock_live.kis.client import KISClient, load_kis_config
from us_stock_live.strategy.target_weights import _resolve_path
from us_stock_live.trading.state import read_json, short_hash, write_json


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Query KIS overseas order/fill history for a saved execution report.")
    parser.add_argument("--execution-json", default="", help="Execution report JSON path.")
    parser.add_argument("--start-date", default="", help="YYYYMMDD. Defaults to today.")
    parser.add_argument("--end-date", default="", help="YYYYMMDD. Defaults to start-date.")
    parser.add_argument("--lookback-days", type=int, default=0, help="If start-date is omitted, query from today minus N days.")
    parser.add_argument(
        "--exchange-code",
        default="",
        help="Optional exchange code override. Defaults to submitted order exchange codes, or NASD if unavailable.",
    )
    parser.add_argument("--symbol", default="%", help="Symbol filter. Default: all.")
    parser.add_argument("--fill-filter", choices=["00", "01", "02"], default="00", help="00 all, 01 filled, 02 open.")
    parser.add_argument("--side-filter", choices=["00", "01", "02"], default="00", help="00 all, 01 sell, 02 buy.")
    parser.add_argument("--sleep-seconds", type=float, default=1.2)
    parser.add_argument("--output-json", default="", help="Optional fill report path.")
    return parser


def _today_yyyymmdd() -> str:
    return datetime.now().strftime("%Y%m%d")


def _date_yyyymmdd(days_ago: int) -> str:
    return (datetime.now() - timedelta(days=max(days_ago, 0))).strftime("%Y%m%d")


def _history_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    output = payload.get("output") or []
    if isinstance(output, dict):
        return [output]
    if isinstance(output, list):
        return [row for row in output if isinstance(row, dict)]
    return []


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


def _order_no_candidates(row: dict[str, Any]) -> set[str]:
    return {
        str(row.get(key) or "").strip()
        for key in [
            "ODNO",
            "odno",
            "ord_no",
            "ORD_NO",
            "orgn_odno",
            "ORGN_ODNO",
            "ft_ord_no",
            "FT_ORD_NO",
            "odno_orgn",
            "ODNO_ORGN",
        ]
        if str(row.get(key) or "").strip()
    }


def _symbol_candidates(row: dict[str, Any]) -> set[str]:
    return {
        str(row.get(key) or "").upper().strip()
        for key in ["pdno", "PDNO", "ovrs_pdno", "OVRS_PDNO", "symb", "SYMB", "ITEM_CD"]
        if str(row.get(key) or "").strip()
    }


def _match_rows(rows: list[dict[str, Any]], execution: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not execution:
        return rows
    order_nos = {
        str(order.get("order_no") or "").strip()
        for order in execution.get("submitted_orders", [])
        if str(order.get("order_no") or "").strip()
    }
    symbols = {
        str(order.get("symbol") or "").upper()
        for order in execution.get("submitted_orders", [])
        if str(order.get("symbol") or "").strip()
    }
    if order_nos:
        return [row for row in rows if _order_no_candidates(row) & order_nos]
    if symbols:
        return [
            row
            for row in rows
            if _symbol_candidates(row) & symbols
        ]
    return rows


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        text = str(value).replace(",", "").strip()
        if not text:
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def _first_number(row: dict[str, Any], keys: list[str]) -> float | None:
    for key in keys:
        value = _to_float(row.get(key))
        if value is not None:
            return value
    return None


FILLED_QTY_KEYS = [
    "tot_ccld_qty",
    "TOT_CCLD_QTY",
    "ccld_qty",
    "CCLD_QTY",
    "ord_ccld_qty",
    "ORD_CCLD_QTY",
    "ft_ccld_qty",
    "FT_CCLD_QTY",
    "ovrs_ccld_qty",
    "OVRS_CCLD_QTY",
    "exec_qty",
    "EXEC_QTY",
]


OPEN_QTY_KEYS = [
    "nccs_qty",
    "NCCS_QTY",
    "rmn_qty",
    "RMN_QTY",
    "ord_psbl_qty",
    "ORD_PSBL_QTY",
]


def _submitted_orders(execution: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not execution:
        return []
    return [
        order
        for order in execution.get("submitted_orders", [])
        if str(order.get("status") or "").lower() == "submitted"
    ]


def _exchange_codes_for_query(execution: dict[str, Any] | None, override: str) -> list[str]:
    override = str(override or "").strip().upper()
    if override:
        return [override]
    codes = sorted(
        {
            str(order.get("exchange_code") or "").strip().upper()
            for order in _submitted_orders(execution)
            if str(order.get("exchange_code") or "").strip()
        }
    )
    return codes or ["NASD"]


def _order_qty(order: dict[str, Any]) -> int:
    try:
        return int(float(str(order.get("qty") or 0).replace(",", "")))
    except (TypeError, ValueError):
        return 0


def _rows_for_order(rows: list[dict[str, Any]], order: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    order_no = str(order.get("order_no") or "").strip()
    symbol = str(order.get("symbol") or "").upper().strip()
    if order_no:
        # An order number identifies the order. Falling back to the symbol would count
        # other orders of the same symbol in the query window as this order's fills.
        exact = [row for row in rows if str(row.get("odno") or row.get("ODNO") or "").strip() == order_no]
        if exact:
            return exact, False
        return [row for row in rows if order_no in _order_no_candidates(row)], False
    if symbol:
        return [row for row in rows if symbol in _symbol_candidates(row)], True
    return [], True


# KIS inquire-ccnl prcs_stat_name for an order that is no longer working
# (filled, or ended by day-end expiry, cancel, or reject).
CLOSED_STATUS_NAMES = {"완료"}


def _order_state(
    matched_rows: list[dict[str, Any]],
    *,
    expected_qty: int,
    filled_qty: float | None,
    open_qty: float | None,
) -> str:
    if not matched_rows:
        return "not_found"
    if filled_qty is not None and filled_qty >= expected_qty > 0:
        return "filled"
    status_names = {str(row.get("prcs_stat_name") or "").strip() for row in matched_rows}
    if (
        filled_qty is not None
        and open_qty is not None
        and open_qty <= 0
        and status_names
        and status_names <= CLOSED_STATUS_NAMES
    ):
        return "closed_unfilled"
    return "open"


def _summarize_order_fill(rows: list[dict[str, Any]], order: dict[str, Any], *, fill_filter: str) -> dict[str, Any]:
    matched_rows, weak_match = _rows_for_order(rows, order)
    expected_qty = _order_qty(order)
    filled_values = [
        value
        for row in matched_rows
        for value in [_first_number(row, FILLED_QTY_KEYS)]
        if value is not None
    ]
    open_values = [
        value
        for row in matched_rows
        for value in [_first_number(row, OPEN_QTY_KEYS)]
        if value is not None
    ]
    filled_qty = sum(filled_values) if filled_values else None
    open_qty = min(open_values) if open_values else None
    qty_known = filled_qty is not None or open_qty is not None
    if filled_qty is not None:
        fully_filled = filled_qty >= expected_qty > 0
    elif open_qty is not None:
        fully_filled = open_qty <= 0 and bool(matched_rows)
    else:
        # Querying filled-only rows is enough to infer presence, but not partial quantity.
        fully_filled = bool(matched_rows) and fill_filter == "01"
    return {
        "symbol": str(order.get("symbol") or "").upper(),
        "order_no": str(order.get("order_no") or ""),
        "side": order.get("side"),
        "expected_qty": expected_qty,
        "matched_rows": len(matched_rows),
        "filled_qty": filled_qty,
        "open_qty": open_qty,
        "qty_known": qty_known,
        "weak_symbol_match": weak_match,
        "fully_filled": fully_filled,
        "order_state": _order_state(
            matched_rows,
            expected_qty=expected_qty,
            filled_qty=filled_qty,
            open_qty=open_qty,
        ),
        "status_names": sorted({str(row.get("prcs_stat_name") or "").strip() for row in matched_rows}),
        "reject_reasons": sorted(
            {str(row.get("rjct_rson_name") or "").strip() for row in matched_rows} - {""}
        ),
    }


def _working_order_summary(row: dict[str, Any], open_qty: float | None) -> dict[str, Any]:
    return {
        "symbol": next(iter(sorted(_symbol_candidates(row))), ""),
        "side": {"01": "sell", "02": "buy"}.get(str(row.get("sll_buy_dvsn_cd") or "").strip(), ""),
        "order_no": str(row.get("odno") or row.get("ODNO") or "").strip(),
        "original_order_no": str(row.get("orgn_odno") or "").strip(),
        "order_date": str(row.get("ord_dt") or "").strip(),
        "order_time": str(row.get("ord_tmd") or "").strip(),
        "order_qty": _first_number(row, ["ft_ord_qty", "FT_ORD_QTY", "ord_qty", "ORD_QTY"]),
        "open_qty": open_qty,
        "status_name": str(row.get("prcs_stat_name") or "").strip(),
    }


def working_orders(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Orders that may still be working at the exchange (LIVE-002 open-order check).

    A day order that ended (filled, expired, cancelled or rejected) has no unfilled quantity
    left. A row whose unfilled quantity cannot be read counts as working, so an unexpected
    reply blocks new orders instead of letting them through.
    """
    working = []
    for row in rows:
        open_qty = _first_number(row, OPEN_QTY_KEYS)
        if open_qty is not None and open_qty <= 0:
            continue
        working.append(_working_order_summary(row, open_qty))
    return working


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
        next_rows = _history_rows(payload)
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
    if args.start_date:
        start_date = args.start_date
        end_date = args.end_date or start_date
    else:
        start_date = _date_yyyymmdd(args.lookback_days)
        end_date = args.end_date or _today_yyyymmdd()

    client = KISClient(load_kis_config())
    client.issue_access_token()
    exchange_codes = _exchange_codes_for_query(execution, args.exchange_code)
    rows: list[dict[str, Any]] = []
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
        next_rows = _history_rows(payload)
        rows.extend(next_rows)
        query_results.append({"exchange_code": exchange_code, "row_count": len(next_rows)})
    query_row_count = len(rows)
    rows = _dedupe_rows(rows)
    matched = _match_rows(rows, execution)
    submitted = _submitted_orders(execution)
    order_fill_status = [
        _summarize_order_fill(rows, order, fill_filter=args.fill_filter)
        for order in submitted
    ]
    fully_filled_count = sum(1 for item in order_fill_status if item["fully_filled"])
    weak_match_used = any(item["weak_symbol_match"] for item in order_fill_status)
    closed_unfilled_count = sum(1 for item in order_fill_status if item["order_state"] == "closed_unfilled")
    all_closed = (
        bool(submitted)
        and not weak_match_used
        and all(item["order_state"] in {"filled", "closed_unfilled"} for item in order_fill_status)
    )
    report = {
        "type": "stock_live_fill_report_v1",
        "fill_report_id": f"fills_{short_hash({'start': start_date, 'end': end_date, 'rows': matched})}",
        "execution_report_id": execution.get("execution_report_id") if execution else None,
        "start_date": start_date,
        "end_date": end_date,
        "exchange_code": exchange_codes[0] if len(exchange_codes) == 1 else "MULTI",
        "exchange_codes": exchange_codes,
        "query_results": query_results,
        "symbol": args.symbol,
        "fill_filter": args.fill_filter,
        "row_count": len(rows),
        "duplicate_row_count": query_row_count - len(rows),
        "matched_count": len(matched),
        "submitted_order_count": len(submitted),
        "matched_submitted_count": sum(1 for item in order_fill_status if item["matched_rows"] > 0),
        "fully_filled_count": fully_filled_count,
        "all_submitted_orders_fully_filled": bool(submitted) and fully_filled_count == len(submitted),
        "weak_match_used": weak_match_used,
        "closed_unfilled_count": closed_unfilled_count,
        "all_submitted_orders_closed": all_closed,
        "order_fill_status": order_fill_status,
        "matched_rows": matched,
    }
    if args.output_json:
        write_json(_resolve_path(args.output_json), report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
