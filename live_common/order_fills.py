"""Read KIS order history rows and tell whether submitted orders are filled, ended or still working.

Shared by the KR and US accounts. Whether an unfilled order has ended is decided by each market's
trading/check_fills.py, because KIS reports it differently for domestic and overseas orders.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from live_common.state import short_hash

# KIS names the same value differently by API and by letter case; the first readable one counts.
ORDER_NO_KEYS = [
    "ODNO", "odno", "ord_no", "ORD_NO", "orgn_odno", "ORGN_ODNO", "ft_ord_no", "FT_ORD_NO", "odno_orgn", "ODNO_ORGN",
]
SYMBOL_KEYS = ["pdno", "PDNO", "ovrs_pdno", "OVRS_PDNO", "symb", "SYMB", "isu_no", "ISU_NO", "item_cd", "ITEM_CD"]
FILLED_QTY_KEYS = [
    "tot_ccld_qty", "TOT_CCLD_QTY", "ccld_qty", "CCLD_QTY", "ord_ccld_qty", "ORD_CCLD_QTY",
    "ft_ccld_qty", "FT_CCLD_QTY", "ovrs_ccld_qty", "OVRS_CCLD_QTY", "exec_qty", "EXEC_QTY",
]
OPEN_QTY_KEYS = ["nccs_qty", "NCCS_QTY", "rmn_qty", "RMN_QTY", "ord_psbl_qty", "ORD_PSBL_QTY"]
ORDER_QTY_KEYS = ["ft_ord_qty", "FT_ORD_QTY", "ord_qty", "ORD_QTY"]


def today_yyyymmdd() -> str:
    return datetime.now().strftime("%Y%m%d")


def query_dates(*, start_date: str, end_date: str, lookback_days: int) -> tuple[str, str]:
    if start_date:
        return start_date, end_date or start_date
    start = datetime.now() - timedelta(days=max(lookback_days, 0))
    return start.strftime("%Y%m%d"), end_date or today_yyyymmdd()


def history_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    output = payload.get("output") or payload.get("output1") or []
    if isinstance(output, dict):
        return [output]
    if isinstance(output, list):
        return [row for row in output if isinstance(row, dict)]
    return []


def order_date(row: dict[str, Any]) -> str:
    return str(row.get("ord_dt") or row.get("ORD_DT") or "").strip()


def to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        text = str(value).replace(",", "").strip()
        return float(text) if text else None
    except (TypeError, ValueError):
        return None


def first_number(row: dict[str, Any], keys: list[str]) -> float | None:
    for key in keys:
        value = to_float(row.get(key))
        if value is not None:
            return value
    return None


def _texts(row: dict[str, Any], keys: list[str]) -> set[str]:
    return {str(row.get(key) or "").strip() for key in keys} - {""}


def order_numbers(row: dict[str, Any]) -> set[str]:
    return _texts(row, ORDER_NO_KEYS)


def symbols(row: dict[str, Any]) -> set[str]:
    return {text.upper() for text in _texts(row, SYMBOL_KEYS)}


def submitted_orders(execution: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [
        order
        for order in (execution or {}).get("submitted_orders", [])
        if str(order.get("status") or "").lower() == "submitted"
    ]


def rows_for_order(rows: list[dict[str, Any]], order: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """The order's rows, and whether they were matched only by symbol (a weak match)."""
    number = str(order.get("order_no") or "").strip()
    symbol = str(order.get("symbol") or "").upper().strip()
    if number:
        # An order number identifies the order. Falling back to the symbol would count
        # other orders of the same symbol in the query window as this order's fills.
        exact = [row for row in rows if str(row.get("odno") or row.get("ODNO") or "").strip() == number]
        if exact:
            return exact, False
        return [row for row in rows if number in order_numbers(row)], False
    if symbol:
        return [row for row in rows if symbol in symbols(row)], True
    return [], True


def rows_of_execution(rows: list[dict[str, Any]], execution: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Every row that names an order of the execution report, cancel rows included; all rows without a report."""
    if not execution:
        return rows
    orders = execution.get("submitted_orders", [])
    numbers = {str(order.get("order_no") or "").strip() for order in orders} - {""}
    if numbers:
        return [row for row in rows if order_numbers(row) & numbers]
    order_symbols = {str(order.get("symbol") or "").upper().strip() for order in orders} - {""}
    if order_symbols:
        return [row for row in rows if symbols(row) & order_symbols]
    return rows


def summarize_order_fill(
    rows: list[dict[str, Any]], order: dict[str, Any], *, fill_filter: str, unfilled_state: Callable[..., str]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fill status of one submitted order, and the rows it came from.

    unfilled_state(matched_rows, filled_qty=, open_qty=) tells closed_unfilled from open.
    """
    matched_rows, weak_match = rows_for_order(rows, order)
    expected_qty = int(to_float(order.get("qty")) or 0)
    filled_values = [value for row in matched_rows if (value := first_number(row, FILLED_QTY_KEYS)) is not None]
    open_values = [value for row in matched_rows if (value := first_number(row, OPEN_QTY_KEYS)) is not None]
    filled_qty = sum(filled_values) if filled_values else None
    open_qty = min(open_values) if open_values else None
    if filled_qty is not None:
        fully_filled = filled_qty >= expected_qty > 0
    elif open_qty is not None:
        fully_filled = open_qty <= 0 and bool(matched_rows)
    else:
        # Querying filled-only rows is enough to infer presence, but not partial quantity.
        fully_filled = bool(matched_rows) and fill_filter == "01"
    if not matched_rows:
        state = "not_found"
    elif filled_qty is not None and filled_qty >= expected_qty > 0:
        state = "filled"
    else:
        state = unfilled_state(matched_rows, filled_qty=filled_qty, open_qty=open_qty)
    summary = {
        "symbol": str(order.get("symbol") or "").upper(),
        "order_no": str(order.get("order_no") or ""),
        "side": order.get("side"),
        "expected_qty": expected_qty,
        "matched_rows": len(matched_rows),
        "filled_qty": filled_qty,
        "open_qty": open_qty,
        "qty_known": filled_qty is not None or open_qty is not None,
        "weak_symbol_match": weak_match,
        "fully_filled": fully_filled,
        "order_state": state,
    }
    return summary, matched_rows


def working_order_summary(row: dict[str, Any]) -> dict[str, Any] | None:
    """None when nothing is left to fill.

    A row whose unfilled quantity cannot be read counts as working, so an unexpected reply blocks
    new orders instead of letting them through.
    """
    open_qty = first_number(row, OPEN_QTY_KEYS)
    if open_qty is not None and open_qty <= 0:
        return None
    return {
        "symbol": next(iter(sorted(symbols(row))), ""),
        "side": {"01": "sell", "02": "buy"}.get(str(row.get("sll_buy_dvsn_cd") or "").strip(), ""),
        "order_no": str(row.get("odno") or row.get("ODNO") or "").strip(),
        "original_order_no": str(row.get("orgn_odno") or "").strip(),
        "order_date": order_date(row),
        "order_time": str(row.get("ord_tmd") or "").strip(),
        "order_qty": first_number(row, ORDER_QTY_KEYS),
        "open_qty": open_qty,
    }


def build_fill_report(
    *,
    type_prefix: str,
    execution: dict[str, Any] | None,
    rows: list[dict[str, Any]],
    order_fill_status: list[dict[str, Any]],
    start_date: str,
    end_date: str,
    query: dict[str, Any],
) -> dict[str, Any]:
    """query: what was asked of the broker (symbol, exchange and so on), written as is."""
    matched_rows = rows_of_execution(rows, execution)
    submitted_count = len(order_fill_status)
    fully_filled_count = sum(1 for item in order_fill_status if item["fully_filled"])
    weak_match_used = any(item["weak_symbol_match"] for item in order_fill_status)
    return {
        "type": f"{type_prefix}_fill_report_v1",
        "fill_report_id": f"fills_{short_hash({'start': start_date, 'end': end_date, 'rows': matched_rows})}",
        "execution_report_id": execution.get("execution_report_id") if execution else None,
        "start_date": start_date,
        "end_date": end_date,
        **query,
        "row_count": len(rows),
        "matched_count": len(matched_rows),
        "submitted_order_count": submitted_count,
        "matched_submitted_count": sum(1 for item in order_fill_status if item["matched_rows"] > 0),
        "fully_filled_count": fully_filled_count,
        "all_submitted_orders_fully_filled": submitted_count > 0 and fully_filled_count == submitted_count,
        "weak_match_used": weak_match_used,
        "closed_unfilled_count": sum(1 for item in order_fill_status if item["order_state"] == "closed_unfilled"),
        "all_submitted_orders_closed": submitted_count > 0
        and not weak_match_used
        and all(item["order_state"] in {"filled", "closed_unfilled"} for item in order_fill_status),
        "order_fill_status": order_fill_status,
        "matched_rows": matched_rows,
    }
