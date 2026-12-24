"""Last look at a set of orders before they are sent: is the account about to do something it never should?

Used by the KR, US and Binance runs. It only records what it finds (mode "record"); orders are not
stopped. Values are signed money amounts in the account's currency. The main check compares the
position after all orders with the position the plan wants; the rest are plain limits.
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
import sys
from typing import Any, Callable

# Fractions of account equity. The profile's "order_guard" object replaces single values.
# max_overshoot: how far the orders together may go past the planned positions.
# Futures: over the 60 days to 2026-12-23 the live strategy (x1.5) held at most 1.76 in total and 0.15 in one market.
STOCK_LIMITS = {"max_overshoot": 0.03, "max_gross": 1.02, "max_weight": 1.02, "max_price_gap": 0.35, "max_equity_drop": 0.15}
FUTURES_LIMITS = {"max_overshoot": 0.03, "max_gross": 2.0, "max_weight": 0.3, "max_price_gap": 0.35, "max_equity_drop": 0.15}


def _past_target(before: float, after: float, target: float) -> float:
    """How far a move from before to after went past the target, or away from it."""
    if after == before:
        return 0.0
    if (after - before) * (target - before) <= 0:  # Away from the target, or already there.
        return abs(after - before)
    return max(0.0, abs(after - before) - abs(target - before))


def review_orders(
    *,
    equity: float,
    holdings: dict[str, float],
    targets: dict[str, float],
    orders: list[dict[str, Any]],
    limits: dict[str, float],
    cash_is_normal: bool,
    previous_equity: float | None = None,
) -> dict[str, Any]:
    """Findings for one account.

    targets: planned position per market after these orders and any later phase (missing = none).
    orders: {"market", "value" (signed change), "price", "reference_price" (optional, an independent price),
    "lot_value" (optional, rounding the plan may add)}.
    cash_is_normal: going to cash is part of the strategy (a notice), not a sign of missing data (a warning).
    """
    findings: list[dict[str, Any]] = []

    def add(code: str, message: str, market: str | None = None, level: str = "warning") -> None:
        findings.append({"code": code, "level": level, "message": message, **({"market": market} if market else {})})

    bad = [order["market"] for order in orders if not (math.isfinite(order["value"]) and math.isfinite(order["price"]) and order["price"] > 0)]
    if bad:
        add("invalid_order", f"주문 금액이나 가격이 올바른 숫자가 아님: {', '.join(bad[:5])}")
    if not (math.isfinite(equity) and equity > 0):
        add("invalid_equity", f"계좌 평가금액이 올바르지 않음: {equity}")
    unknown = [market for values in (holdings, targets) for market, value in values.items() if not math.isfinite(value)]
    if unknown:
        add("invalid_position", f"보유나 목표 금액이 올바른 숫자가 아님: {', '.join(unknown[:5])}")
    if findings:
        return {"mode": "record", "status": "warning", "findings": findings, "limits": limits}

    after, lots = dict(holdings), {}
    for order in orders:
        after[order["market"]] = after.get(order["market"], 0.0) + order["value"]
        # Closing completely needs no rounding, so one share too many is already past the target.
        lots[order["market"]] = float(order.get("lot_value") or 0.0) if targets.get(order["market"]) else 0.0
    gross_before, gross_after, gross_target = (sum(abs(v) for v in d.values()) / equity for d in (holdings, after, targets))
    weights = {market: abs(value) / equity for market, value in after.items()}

    past = {market: max(0.0, _past_target(holdings.get(market, 0.0), after[market], targets.get(market, 0.0)) - lot)
            for market, lot in lots.items()}
    overshoot = sum(past.values()) / equity
    if overshoot > limits["max_overshoot"]:
        worst = max(past, key=past.get)
        add("past_target", f"주문이 계획한 보유를 계좌의 {overshoot:.0%}만큼 넘어섬 (가장 큰 종목 {worst})", worst)
    if gross_after > limits["max_gross"] and gross_after > gross_before:
        add("gross_too_large", f"주문 뒤 총 보유가 계좌의 {gross_after:.0%} (기준 {limits['max_gross']:.0%})")
    for market, weight in weights.items():
        if weight > limits["max_weight"] and weight > abs(holdings.get(market, 0.0)) / equity:
            add("weight_too_large", f"{market} 비중이 계좌의 {weight:.0%} (기준 {limits['max_weight']:.0%})", market)
    if orders and gross_before > 0.2 and gross_target < 0.1 * gross_before:
        add("goes_to_cash", f"보유 {gross_before:.0%}를 거의 모두 정리하고 현금으로 감",
            level="notice" if cash_is_normal else "warning")
    for order in orders:
        reference = order.get("reference_price")
        if reference and math.isfinite(reference) and reference > 0:
            gap = order["price"] / reference - 1
            if abs(gap) > limits["max_price_gap"]:
                add("price_gap", f"{order['market']} 가격이 비교 가격과 {gap:+.0%} 차이", order["market"])
    if previous_equity and math.isfinite(previous_equity) and previous_equity > 0:
        change = equity / previous_equity - 1
        if change < -limits["max_equity_drop"]:
            add("equity_drop", f"계좌 평가금액이 지난 실행보다 {change:+.0%}")
    return {
        "mode": "record", "status": "warning" if any(item["level"] == "warning" for item in findings) else "clear",
        "findings": findings, "limits": limits,
        "gross_before": gross_before, "gross_after": gross_after, "gross_target": gross_target, "past_target": overshoot,
        "largest_weight_after": max(weights.values(), default=0.0),
        "traded": sum(abs(order["value"]) for order in orders) / equity,
    }


def safe_review(build: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """The review, or its error: recording must never change whether an order is sent."""
    try:
        result = build()
    except Exception as exc:
        result = {"mode": "record", "status": "error", "error": f"{type(exc).__name__}: {exc}", "findings": []}
    print(f"order_guard={result['status']}" + "".join(f" [{item['code']}] {item['message']}" for item in result["findings"]), file=sys.stderr)
    return result


def review_warnings(review: dict[str, Any] | None) -> list[str]:
    """What a person should know about one recorded review."""
    review = review or {}
    if review.get("status") == "error":
        return [f"주문 검사가 실패함 ({review.get('error')})"]
    return [f"주문 검사: {item['message']}" for item in review.get("findings") or [] if item.get("level") == "warning"]


def _last_snapshot_equity(folder: Path, currency: str) -> float | None:
    path = folder / "latest_account_snapshot.json"
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8")).get({"krw": "total_eval_krw", "usd": "estimated_total_usd"}[currency])
    return float(value) if value else None


def review_stock_plan(plan: dict[str, Any], profile: dict[str, Any], *, currency: str, snapshot_dir: Path | None = None) -> dict[str, Any]:
    """KR/US rebalance plan (currency "krw" or "usd"): holdings and orders are in the plan's rows."""
    rows = plan.get("rows") or []
    price = f"price_{currency}"
    orders = [
        {"market": str(row["symbol"]), "price": float(row[price]), "lot_value": float(row[price]),
         "reference_price": row.get(f"previous_close_{currency}"),
         "value": float(row["order_qty"]) * float(row[price]) * (1 if str(row["action"]).lower() == "buy" else -1)}
        for row in rows if float(row.get("order_qty") or 0) > 0 and str(row.get("action")).lower() in ("buy", "sell")
    ]
    return review_orders(
        equity=float(plan[f"equity_{currency}"]),
        holdings={str(row["symbol"]): float(row.get(f"current_value_{currency}") or 0.0) for row in rows},
        targets={str(row["symbol"]): float(plan[f"equity_{currency}"]) * float(row.get("target_weight") or 0.0) for row in rows},
        orders=orders, limits={**STOCK_LIMITS, **(profile.get("order_guard") or {})}, cash_is_normal=True,
        previous_equity=_last_snapshot_equity(snapshot_dir, currency) if snapshot_dir else None,
    )


def _last_run_equity(path: Path) -> float | None:
    """Margin balance after the last trading run in exchange_runs.csv."""
    if not path.exists():
        return None
    with path.open(encoding="utf-8-sig", newline="") as handle:
        values = [row["margin_balance_after"] for row in csv.DictReader(handle) if row.get("trading") == "True"]
    return float(values[-1]) if values and values[-1] else None


def review_futures_orders(
    orders: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    *,
    planned: dict[str, float],
    reference_prices: dict[str, float],
    equity: float,
    profile: dict[str, Any],
    runs_csv: Path,
    strategy_switched: bool = False,
) -> dict[str, Any]:
    """Binance planned_orders and position_risk of one run, both by exchange symbol.

    planned: signed quantity per symbol after the plan. reference_prices: last completed bar's close, for markets
    the account does not hold yet (held ones use the exchange's mark price).
    """
    marks = {item["symbol"]: float(item.get("markPrice") or 0.0) for item in positions}
    # One price per market for holdings, orders and targets, so price moves do not look like wrong quantities.
    prices = {**{item["symbol"]: marks[item["symbol"]] or float(item.get("entryPrice") or 0.0) for item in positions},
              **{order["symbol"]: float(order["planned_price"]) for order in orders}}
    return review_orders(
        equity=equity,
        holdings={item["symbol"]: float(item["positionAmt"]) * prices[item["symbol"]]
                  for item in positions if float(item.get("positionAmt") or 0.0) != 0.0},
        orders=[{"market": order["symbol"], "price": float(order["planned_price"]),
                 "reference_price": marks.get(order["symbol"]) or reference_prices.get(order["symbol"]),
                 "value": float(order["quantity"]) * float(order["planned_price"]) * (1 if order["side"] == "BUY" else -1)}
                for order in orders],
        targets={symbol: quantity * prices.get(symbol, 0.0) for symbol, quantity in planned.items() if quantity},
        limits={**FUTURES_LIMITS, **(profile.get("order_guard") or {})},
        # Dozens of markets change on their own days, so closing nearly all at once is never routine.
        cash_is_normal=strategy_switched,
        previous_equity=_last_run_equity(runs_csv),
    )
