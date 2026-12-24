"""Submit one saved rebalance plan. Shared by the KR and US stock accounts.

The order of steps is what keeps an account safe: blockers, then the broker's own list of working
orders, then a report on disk before the first order and after every reply (LIVE-002). Each
market's trading/execute_plan.py supplies the broker calls and the price of an order.
"""
from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from live_common import live_folder
from live_common.kis_base import KISError, KISOutcomeUnknownError
from live_common.order_guard import review_stock_plan, safe_review
from live_common.state import (
    UNCERTAIN_ORDER_STATUSES,
    load_state,
    mark_plan_submitted,
    read_json,
    short_hash,
    write_json,
)
from live_common.target_weights import _resolve_path

ROOT_DIR = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class OrderMarket:
    """Broker calls and rules that differ between the accounts."""

    folder: str  # kr_stock_live or us_stock_live
    type_prefix: str
    currency: str
    outside_hours_reason: str
    market_is_open: Callable[[], bool]
    load_config: Callable[[dict[str, Any]], Any]  # profile -> KIS config
    make_client: Callable[[Any], Any]
    open_orders: Callable[[Any, dict[str, Any], list[dict[str, Any]]], dict[str, Any]]  # client, profile, plan orders
    order_fields: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]  # profile, plan row -> saved fields
    send: Callable[[Any, dict[str, Any]], dict[str, Any]]  # client, saved fields -> broker reply
    state_path_for_profile: Callable[[Path], Path]


def order_no(payload: dict[str, Any]) -> str | None:
    output = payload.get("output") or {}
    if isinstance(output, list) and output:
        output = output[0]
    if not isinstance(output, dict):
        return None
    return output.get("ODNO") or output.get("odno") or output.get("order_no")


def planned_orders(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row
        for row in plan.get("rows", [])
        if row.get("action") in {"buy", "sell"} and int(row.get("order_qty") or 0) > 0
    ]


def build_execution_report(
    *, plan: dict[str, Any], type_prefix: str, execute: bool, settings: dict[str, Any]
) -> dict[str, Any]:
    orders = planned_orders(plan)
    seed = {
        "plan_id": plan.get("plan_id"),
        "execute": execute,
        "orders": [
            {"symbol": row.get("symbol"), "action": row.get("action"), "qty": row.get("order_qty")}
            for row in orders
        ],
    }
    return {
        "type": f"{type_prefix}_execution_report_v1",
        "execution_report_id": f"exec_{short_hash(seed)}",
        "plan_id": plan.get("plan_id"),
        "plan_hash": plan.get("plan_hash"),
        "profile_json": plan.get("profile_json"),
        "phase": plan.get("phase"),
        "execute": execute,
        **settings,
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


def open_order_check(query: Callable[[], dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """Broker-side check before the first order (LIVE-002).

    Any order still working at the broker blocks new orders, whether or not a local record
    names it: a new plan from current holdings and cash would repeat it. A check that cannot
    run, or reads an incomplete order list, also blocks.
    """
    try:
        check = query()
    except Exception as exc:  # The check must not let orders through when it fails.
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}, ["open_order_check_failed"]
    blockers = []
    if check["more_pages"]:
        blockers.append("open_order_check_incomplete")
    if check["working_orders"]:
        blockers.append("open_orders_at_broker")
    check["status"] = "blocked" if blockers else "clear"
    return check, blockers


def _plan_blockers(plan: dict[str, Any], report: dict[str, Any]) -> list[str]:
    blockers: list[str] = []
    if plan.get("phase") == "full":
        blockers.append("phase_full_is_review_only")
    if not plan.get("rebalance_allowed"):
        blockers.append(f"rebalance_not_allowed:{plan.get('rebalance_reason')}")
    if not report["orders"]:
        blockers.append("no_nonzero_orders")
    return blockers


def _print_report(report: dict[str, Any]) -> None:
    print(json.dumps(report, ensure_ascii=False, indent=2))


def submit_plan(market: OrderMarket, args: argparse.Namespace, *, settings: dict[str, Any]) -> int:
    """Exit code: 0 done (or dry-run), 1 an order failed or its outcome is unknown, 2 blocked.

    settings are the order options written into the report.
    """
    if args.execute:
        live_folder.require_live_folder()
    plan_path = _resolve_path(args.plan_json)
    plan = read_json(plan_path)
    profile = read_json(_resolve_path(plan["profile_json"]))
    report = build_execution_report(
        plan=plan, type_prefix=market.type_prefix, execute=args.execute, settings=settings
    )
    snapshot_dir = ROOT_DIR / market.folder / ".cache" / "performance" / Path(plan["profile_json"]).stem
    report["order_guard"] = safe_review(
        lambda: review_stock_plan(plan, profile, currency=market.currency, snapshot_dir=snapshot_dir)
    )

    blockers = _plan_blockers(plan, report)
    config = market.load_config(profile)
    if args.execute and config.env == "live" and not args.confirm_live:
        blockers.append("missing_confirm_live")
    if args.execute and not args.ignore_market_hours and not market.market_is_open():
        blockers.append(market.outside_hours_reason)
    report["blocked_reasons"] = blockers
    report["blocked_reason"] = blockers[0] if blockers else None
    if blockers:
        if args.output_json:
            write_json(_resolve_path(args.output_json), report)
        _print_report(report)
        return 2 if args.execute else 0

    client = market.make_client(config)
    client.issue_access_token()
    report_path = _report_path(args.output_json, plan_path, execute=args.execute)
    if args.execute:
        check, check_blockers = open_order_check(lambda: market.open_orders(client, profile, report["orders"]))
        report["open_order_check"] = check
        if check_blockers:
            report["blocked_reasons"] = check_blockers
            report["blocked_reason"] = check_blockers[0]
            write_json(report_path, report)
            _print_report(report)
            return 2
        # The report is on disk before the first order leaves and after every reply, so an
        # interrupted run leaves a record of what may have been sent.
        report["submission_status"] = "submitting"
        write_json(report_path, report)
        time.sleep(max(args.sleep_seconds, 0.0))
    for index, row in enumerate(report["orders"]):
        if index:
            time.sleep(max(args.sleep_seconds, 0.0))
        submitted: dict[str, Any] = {**market.order_fields(profile, row), "dry_run": not args.execute}
        report["submitted_orders"].append(submitted)
        if not args.execute:
            submitted["status"] = "dry_run"
            continue
        submitted["status"] = "sending"
        write_json(report_path, report)
        try:
            response = market.send(client, submitted)
            submitted["status"] = "submitted"
            submitted["order_no"] = order_no(response)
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
    if args.execute and any(status == "submitted" or status in UNCERTAIN_ORDER_STATUSES for status in statuses):
        if args.state_json:
            state_path = _resolve_path(args.state_json)
        else:
            state_path = market.state_path_for_profile(_resolve_path(plan["profile_json"]))
        write_json(state_path, mark_plan_submitted(load_state(state_path), plan, execution_report=report))

    _print_report(report)
    failed = any(status == "error" or status in UNCERTAIN_ORDER_STATUSES for status in statuses)
    return 1 if failed else 0
