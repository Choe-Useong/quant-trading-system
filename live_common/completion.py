"""Record that a signal change has been carried out. Shared by the KR and US stock runners."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

from live_common.rebalance_policy import CASH_TOPUP_REASON, CASH_TOPUP_WAITING_BUY_REASON
from live_common.state import load_state, mark_plan_executed, read_json, write_json

# Share of a sale that must show up as cash. The 22 live sales up to 2026-12-17 gave 0.98-1.02.
MIN_SALE_PROCEEDS_IN_CASH = 0.75


def record_completion(plan_path: Path, state_path: Path, *, note: str = "") -> dict[str, Any]:
    """Save the plan's signal change as executed, so later runs do not trade it again."""
    plan = read_json(plan_path)
    state = mark_plan_executed(load_state(state_path), plan, execution_note=note)
    write_json(state_path, state)
    summary = {
        "state_json": str(state_path),
        "plan_id": plan.get("plan_id"),
        "last_executed_change_timestamp": state.get("last_executed_change_timestamp"),
        "last_executed_plan_id": state.get("last_executed_plan_id"),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return summary


def plan_reached_target(plan: dict[str, Any]) -> bool:
    """True when a buy-phase plan without orders means the holdings already match the target.

    A plan also has no orders when cash is short, a price is missing or a sale is still needed;
    those are not complete and must be planned again.
    """
    if not plan.get("rebalance_allowed") or not plan.get("last_change_timestamp"):
        return False
    if plan.get("trade_mode") != "signal-change-only":
        return False
    if plan.get("rebalance_reason") in {CASH_TOPUP_REASON, CASH_TOPUP_WAITING_BUY_REASON}:
        return False
    for row in plan["rows"]:
        target_weight, current_qty = float(row["target_weight"]), float(row["current_qty"])
        if target_weight <= 0 and current_qty <= 0:
            continue
        price = float(row["price_usd"] if "price_usd" in row else row["price_krw"])
        if price <= 0 or int(row["raw_order_qty"]) > 0:
            return False
        if target_weight > 0 and current_qty <= 0:
            return False
    return True


def sale_proceeds_arrived(sell_plan: dict[str, Any], buy_plan: dict[str, Any]) -> bool:
    """False while sold money is missing from cash, which would shrink equity and the buy targets."""
    if not any(float(row["target_weight"]) > 0 for row in buy_plan["rows"]):
        return True  # Nothing to buy, so the amount of cash does not matter.
    unit = "usd" if "cash_usd" in sell_plan else "krw"
    gained = float(buy_plan[f"cash_{unit}"]) - float(sell_plan[f"cash_{unit}"])
    return gained >= MIN_SALE_PROCEEDS_IN_CASH * float(sell_plan[f"planned_sell_notional_{unit}"])


def finish_without_buy_orders(
    auto_state: dict[str, Any],
    *,
    after_sell: bool,
    record: bool,
    state_path: Path,
    resolve_path: Callable[[str], Path],
) -> dict[str, Any]:
    """End a run whose buy phase had no orders; returns the report to write (LIVE-010).

    With record, the signal change is saved as executed if the holdings match the target.
    Without that, every later run would plan the same change again and trade on price drift.

    auto_state["unsettled_sell_plan"] is the last filled sale. It stays until its money is seen
    in cash, so a later run cannot take a low cash figure for a reached target.
    """
    # A buy from an earlier run may still be working and hold cash; day orders are gone by the next run.
    buy_may_be_working = bool(auto_state.pop("buy_uncertain_count", 0)) or "interrupted_submission" in auto_state
    reached = False
    if record and not buy_may_be_working and auto_state.get("buy_plan"):
        buy_path = resolve_path(str(auto_state["buy_plan"]))
        buy_plan = read_json(buy_path)
        sell_plan = auto_state.get("unsettled_sell_plan")
        reached = plan_reached_target(buy_plan) and (
            not sell_plan or sale_proceeds_arrived(read_json(resolve_path(str(sell_plan))), buy_plan)
        )
        if reached:
            record_completion(buy_path, state_path, note="auto_rebalance_target_reached")
            auto_state.pop("unsettled_sell_plan", None)
    auto_state["phase"] = "done" if reached else "idle"
    if reached:
        auto_state["reason"] = "sell_filled_marked_executed" if after_sell else "target_reached_marked_executed"
    else:
        auto_state["reason"] = "sell_filled_no_buy_orders" if after_sell else "no_sell_or_buy_orders"
    action = "finalized" if reached and after_sell else "noop"
    return {"action": action, "phase": "buy", "reason": auto_state["reason"]}


def mark_executed_main(
    *, resolve_path: Callable[[str], Path], state_path_for_profile: Callable[[Path], Path]
) -> int:
    """Command line used after fills were confirmed by hand (mark_executed.py of each market)."""
    parser = argparse.ArgumentParser(description="Mark a saved rebalance plan as executed after fill confirmation.")
    parser.add_argument("--plan-json", required=True, help="Saved rebalance plan JSON path.")
    parser.add_argument("--state-json", default="", help="State JSON path. Defaults by the profile in the plan.")
    parser.add_argument("--note", default="", help="Execution note, for example manual fill ticket IDs.")
    parser.add_argument("--confirm", action="store_true", help="Required: records the change event as completed.")
    args = parser.parse_args()
    if not args.confirm:
        print("Refusing to mark executed without --confirm", file=sys.stderr)
        return 2
    plan_path = resolve_path(args.plan_json)
    if args.state_json:
        state_path = resolve_path(args.state_json)
    else:
        state_path = state_path_for_profile(resolve_path(read_json(plan_path)["profile_json"]))
    record_completion(plan_path, state_path, note=args.note)
    return 0
