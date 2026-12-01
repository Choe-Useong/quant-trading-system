#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from live_common.kis_base import KISOutcomeUnknownError
from us_stock_live.kis.client import KISClient, KISError, load_kis_config, redacted_account
from us_stock_live.strategy.target_weights import _resolve_path
from us_stock_live.trading.check_fills import query_open_orders
from us_stock_live.trading.state import (
    load_state,
    mark_plan_submitted,
    read_json,
    short_hash,
    state_path_for_profile,
    write_json,
)
from live_common.state import UNCERTAIN_ORDER_STATUSES as UNCERTAIN_STATUSES


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Submit or dry-run a saved stock-live rebalance plan.")
    parser.add_argument("--plan-json", required=True, help="Saved rebalance plan JSON path.")
    parser.add_argument("--state-json", default="", help="Optional state JSON path. Defaults by profile in plan.")
    parser.add_argument("--output-json", default="", help="Optional execution report path.")
    parser.add_argument("--execute", action="store_true", help="Actually submit orders to KIS. Omit for dry-run.")
    parser.add_argument("--confirm-live", action="store_true", help="Required with --execute when KIS_ENV=live.")
    parser.add_argument("--ignore-market-hours", action="store_true", help="Allow --execute outside US regular hours.")
    parser.add_argument("--limit-buffer-pct", type=float, default=0.0, help="Buy raises and sell lowers limit by this percent.")
    parser.add_argument("--sleep-seconds", type=float, default=1.2, help="Delay between order submissions.")
    return parser


def _read_profile(payload: dict[str, Any]) -> dict[str, Any]:
    profile_json = _resolve_path(payload["profile_json"])
    return read_json(profile_json)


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


def _order_no(payload: dict[str, Any]) -> str | None:
    output = payload.get("output") or {}
    if isinstance(output, list) and output:
        output = output[0]
    if not isinstance(output, dict):
        return None
    return output.get("ODNO") or output.get("odno") or output.get("order_no")


def _planned_orders(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row
        for row in plan.get("rows", [])
        if row.get("action") in {"buy", "sell"} and int(row.get("order_qty") or 0) > 0
    ]


def build_execution_report(
    *,
    plan: dict[str, Any],
    execute: bool,
    limit_buffer_pct: float,
) -> dict[str, Any]:
    orders = _planned_orders(plan)
    seed = {
        "plan_id": plan.get("plan_id"),
        "execute": execute,
        "orders": [
            {"symbol": row.get("symbol"), "action": row.get("action"), "qty": row.get("order_qty")}
            for row in orders
        ],
    }
    return {
        "type": "stock_live_execution_report_v1",
        "execution_report_id": f"exec_{short_hash(seed)}",
        "plan_id": plan.get("plan_id"),
        "plan_hash": plan.get("plan_hash"),
        "profile_json": plan.get("profile_json"),
        "phase": plan.get("phase"),
        "execute": execute,
        "limit_buffer_pct": limit_buffer_pct,
        "orders": orders,
        "submitted_orders": [],
        "blocked_reason": None,
        "blocked_reasons": [],
    }


def _report_path(output_json: str, plan_path: Path, *, execute: bool) -> Path | None:
    """Where the execution report is written; an executing run always writes one (LIVE-002)."""
    if output_json:
        return _resolve_path(output_json)
    if execute:
        return plan_path.with_name(f"{plan_path.stem}_execution_{datetime.now():%Y%m%d_%H%M%S}.json")
    return None


def _open_order_exchange_codes(profile: dict[str, Any], orders: list[dict[str, Any]]) -> list[str]:
    kis = profile.get("kis") or {}
    codes = {str(kis.get("default_balance_exchange") or "AMEX")}
    codes.update(str(setting.get("balance_exchange") or "") for setting in (kis.get("symbols") or {}).values())
    codes.update(_order_exchange(profile, str(row.get("symbol") or "")) for row in orders)
    return sorted(code for code in codes if code)


def _open_order_check(
    client: KISClient,
    *,
    exchange_codes: list[str],
    sleep_seconds: float,
) -> tuple[dict[str, Any], list[str]]:
    """Broker-side check before the first order (LIVE-002).

    Any order still working at the broker blocks new orders, whether or not a local record
    names it: a new plan from current holdings and cash would repeat it. A check that cannot
    run, or reads an incomplete order list, also blocks.
    """
    try:
        check = query_open_orders(client, exchange_codes=exchange_codes, sleep_seconds=sleep_seconds)
    except Exception as exc:  # The check must not let orders through when it fails.
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}, ["open_order_check_failed"]
    blockers = []
    if check["more_pages"]:
        blockers.append("open_order_check_incomplete")
    if check["working_orders"]:
        blockers.append("open_orders_at_broker")
    check["status"] = "blocked" if blockers else "clear"
    return check, blockers


def main() -> int:
    args = build_parser().parse_args()
    plan_path = _resolve_path(args.plan_json)
    plan = read_json(plan_path)
    profile = _read_profile(plan)
    report = build_execution_report(plan=plan, execute=args.execute, limit_buffer_pct=args.limit_buffer_pct)

    blockers: list[str] = []
    if plan.get("phase") == "full":
        blockers.append("phase_full_is_review_only")
    if not plan.get("rebalance_allowed"):
        blockers.append(f"rebalance_not_allowed:{plan.get('rebalance_reason')}")
    if not report["orders"]:
        blockers.append("no_nonzero_orders")

    config = load_kis_config()
    if args.execute and config.env == "live" and not args.confirm_live:
        blockers.append("missing_confirm_live")
    if args.execute and not args.ignore_market_hours and not _regular_us_market_is_open():
        blockers.append("outside_us_regular_market_hours")
    report["blocked_reasons"] = blockers
    report["blocked_reason"] = blockers[0] if blockers else None

    if blockers:
        if args.output_json:
            write_json(_resolve_path(args.output_json), report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2 if args.execute else 0

    client = KISClient(config)
    client.issue_access_token()
    report_path = _report_path(args.output_json, plan_path, execute=args.execute)
    if args.execute:
        check, check_blockers = _open_order_check(
            client,
            exchange_codes=_open_order_exchange_codes(profile, report["orders"]),
            sleep_seconds=args.sleep_seconds,
        )
        report["open_order_check"] = check
        if check_blockers:
            report["blocked_reasons"] = check_blockers
            report["blocked_reason"] = check_blockers[0]
            write_json(report_path, report)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 2
        # The report is on disk before the first order leaves and after every reply, so an
        # interrupted run leaves a record of what may have been sent.
        report["submission_status"] = "submitting"
        write_json(report_path, report)
        time.sleep(max(args.sleep_seconds, 0.0))
    for index, row in enumerate(report["orders"]):
        if index:
            time.sleep(max(args.sleep_seconds, 0.0))
        symbol = str(row["symbol"]).upper()
        side = str(row["action"]).lower()
        qty = int(row["order_qty"])
        exchange = _order_exchange(profile, symbol)
        limit_price = _limit_price(row, buffer_pct=args.limit_buffer_pct)
        submitted: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "exchange_code": exchange,
            "limit_price": limit_price,
            "dry_run": not args.execute,
        }
        report["submitted_orders"].append(submitted)
        if not args.execute:
            submitted["status"] = "dry_run"
            continue
        submitted["status"] = "sending"
        write_json(report_path, report)
        try:
            response = client.overseas_order(
                side=side,
                symbol=symbol,
                qty=qty,
                limit_price=limit_price,
                exchange_code=exchange,
                order_division="00",
            )
            submitted["status"] = "submitted"
            submitted["order_no"] = _order_no(response)
            submitted["response"] = response
        except KISOutcomeUnknownError as exc:
            submitted["status"] = "uncertain"
            submitted["error"] = str(exc)
        except KISError as exc:
            submitted["status"] = "error"
            submitted["error"] = str(exc)
        except Exception as exc:  # The order may have left before the failure.
            submitted["status"] = "uncertain"
            submitted["error"] = f"{type(exc).__name__}: {exc}"
        write_json(report_path, report)
        if submitted["status"] == "uncertain":
            # Stop: the next run reads the broker's order list before any new order.
            report["stopped_reason"] = "order_outcome_unknown"
            break

    if args.execute:
        report["submission_status"] = "stopped" if report.get("stopped_reason") else "complete"
        report["unsent_order_count"] = len(report["orders"]) - len(report["submitted_orders"])
    if report_path is not None:
        write_json(report_path, report)
    statuses = [str(order.get("status") or "") for order in report["submitted_orders"]]
    if args.execute and any(status == "submitted" or status in UNCERTAIN_STATUSES for status in statuses):
        profile_json = _resolve_path(plan["profile_json"])
        state_path = _resolve_path(args.state_json) if args.state_json else state_path_for_profile(profile_json)
        state = load_state(state_path)
        state = mark_plan_submitted(state, plan, execution_report=report)
        write_json(state_path, state)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    failed = any(status == "error" or status in UNCERTAIN_STATUSES for status in statuses)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
