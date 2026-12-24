from __future__ import annotations

from dataclasses import dataclass
from typing import Any


CHANGE_ALREADY_EXECUTED = "change_event_already_executed"
CASH_TOPUP_REASON = "cash_topup"
CASH_TOPUP_WAITING_BUY_REASON = "cash_topup_waiting_buy_phase"
CASH_PCT_TOLERANCE = 1e-12  # 0.35 - 0.25 is 0.0999...98 in float; keep the exact boundary inclusive


def parse_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def cash_topup_config(profile: dict[str, Any]) -> tuple[bool, float]:
    trading = profile.get("trading") if isinstance(profile.get("trading"), dict) else {}
    enabled = parse_bool(trading.get("cash_topup_enabled"), default=False)
    try:
        min_cash_pct = float(trading.get("cash_topup_min_cash_pct") or 0.0)
    except (TypeError, ValueError):
        min_cash_pct = 0.0
    return enabled, max(min_cash_pct, 0.0)


def evaluate_cash_topup(
    *,
    phase: str,
    rebalance_reason: str,
    cash: float,
    equity: float,
    enabled: bool,
    min_cash_pct: float,
    target_weight_total: float = 1.0,
) -> dict[str, Any]:
    """Top up toward the targets only when cash exceeds the targets' own cash share by min_cash_pct.

    target_cash_pct = max(1 - target_weight_total, 0); with fully invested targets this is the plain cash check.
    """
    cash_pct = float(cash) / float(equity) if float(equity) > 0 else 0.0
    target_cash_pct = max(1.0 - float(target_weight_total), 0.0)
    excess_cash_pct = cash_pct - target_cash_pct
    needed = (
        bool(enabled)
        and rebalance_reason == CHANGE_ALREADY_EXECUTED
        and float(equity) > 0
        and excess_cash_pct + CASH_PCT_TOLERANCE >= float(min_cash_pct)
    )
    return {
        "enabled": bool(enabled),
        "min_cash_pct": float(min_cash_pct),
        "cash_pct": cash_pct,
        "target_cash_pct": target_cash_pct,
        "excess_cash_pct": excess_cash_pct,
        "needed": needed,
        "buy_allowed": needed and phase in {"buy", "full"},
        "reason": CASH_TOPUP_REASON if needed else "",
    }


def signal_change_decision(
    *,
    trade_mode: str,
    bootstrap_policy: str,
    change_timestamp: Any,
    last_executed_change_timestamp: Any,
    strategy_holdings_present: bool,
) -> tuple[bool, str]:
    """Whether the current signal change may be traded, and why; each change is traded once."""
    if trade_mode != "signal-change-only":
        return True, "always"
    if not change_timestamp:
        return False, "no_signal_change_event"
    if last_executed_change_timestamp == change_timestamp:
        return False, CHANGE_ALREADY_EXECUTED
    if last_executed_change_timestamp:
        return True, "new_unexecuted_change_event"
    if bootstrap_policy == "always":
        return True, "bootstrap_state_missing"
    if bootstrap_policy == "empty-account" and not strategy_holdings_present:
        return True, "bootstrap_empty_account"
    return False, "state_missing_bootstrap_blocked"


@dataclass(frozen=True)
class RebalanceDecision:
    allowed: bool
    reason: str
    topup: bool  # only buy with excess cash; the signal change itself is already executed
    topup_buy_allowed: bool
    report_fields: dict[str, Any]


def decide_rebalance(
    *,
    profile: dict[str, Any],
    phase: str,
    trade_mode: str,
    bootstrap_policy: str,
    change_timestamp: Any,
    last_executed_change_timestamp: Any,
    strategy_holdings_present: bool,
    cash: float,
    equity: float,
    target_weight_total: float,
) -> RebalanceDecision:
    allowed, reason = signal_change_decision(
        trade_mode=trade_mode,
        bootstrap_policy=bootstrap_policy,
        change_timestamp=change_timestamp,
        last_executed_change_timestamp=last_executed_change_timestamp,
        strategy_holdings_present=strategy_holdings_present,
    )
    enabled, min_cash_pct = cash_topup_config(profile)
    topup = evaluate_cash_topup(
        phase=phase,
        rebalance_reason=reason,
        cash=cash,
        equity=equity,
        enabled=enabled,
        min_cash_pct=min_cash_pct,
        target_weight_total=target_weight_total,
    )
    if topup["needed"]:
        reason = CASH_TOPUP_REASON if topup["buy_allowed"] else CASH_TOPUP_WAITING_BUY_REASON
    return RebalanceDecision(
        allowed=allowed or topup["needed"],
        reason=reason,
        topup=topup["needed"],
        topup_buy_allowed=topup["buy_allowed"],
        report_fields={
            "strategy_holdings_present": strategy_holdings_present,
            "cash_topup_enabled": enabled,
            "cash_topup_min_cash_pct": min_cash_pct,
            "cash_topup_cash_pct": topup["cash_pct"],
            "cash_topup_target_cash_pct": topup["target_cash_pct"],
            "cash_topup_excess_cash_pct": topup["excess_cash_pct"],
            "cash_topup_needed": topup["needed"],
            "cash_topup_buy_allowed": topup["buy_allowed"],
        },
    )


def apply_phase(rows: list[dict[str, Any]], phase: str, *, currency: str) -> None:
    """Keep only the sells or only the buys of a plan; "full" keeps both and is for review."""
    if phase == "full":
        return
    for row in rows:
        row["phase_blocked"] = row["raw_action"] != phase
        if row["phase_blocked"]:
            row["action"] = "hold"
            row["order_qty"] = 0
            row[f"order_notional_{currency}"] = 0.0
