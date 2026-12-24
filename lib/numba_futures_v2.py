"""Array-based, research-only USDT linear futures execution.

One account, isolated position collateral or a whole-account cross wallet, chronological
market orders. Contract rules and the liquidation observation model are explicit inputs; no network or
Freqtrade objects are used by this engine. See notes/numba_futures_v2.md.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_CEILING
from importlib.metadata import version
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from numba import njit

from lib.backtest_engine_v2 import (BacktestResultV2, FuturesBankruptcyError,
    numba_data_policies, select_numba_execution_markets_v2, observed_funding_uncertainties_v2, record_data_policy_audit_v2,
    funding_usage_starts_v2)
from lib.dataframes import (cache_data_usage_mask, cache_unverified_lifecycle_records, cache_instrument_records, release_read_buffers,
                            cache_funding_start_adjustments)
from lib.funding_schedule_v2 import funding_settlement_index, prepare_funding_observations
from lib.vectorbt_adapter import VectorBTSpec


# Event fields are numeric inside the compiled kernel. Text conversion is outside.
EVENT_COLUMNS = [
    "bar", "market", "trade_id", "kind", "amount", "price", "fee",
    "realized_pnl", "position_margin", "funding_pnl", "liquidation_fee",
    "insurance_credit", "phase", "reason", "full_close", "entry_fill",
    "position_quantity", "requested_quantity",
]
REASONS = {
    1: "entry", 2: "resize", 3: "v2_rebalance", 4: "liquidation",
    5: "force_exit", 10: "below_quantity_precision", 11: "below_minimum_quantity",
    12: "below_minimum_notional", 13: "insufficient_margin",
    14: "outside_contract_brackets", 15: "exceeds_bracket_leverage",
    16: "unavailable_data", 17: "entry_below_maintenance",
    18: "target_replaced", 19: "liquidation_cancels_target",
    20: "observed_history_end",
    21: "delisting_last_open",
    22: "time_exit",
    23: "time_exit_requires_flat_reset",
    24: "partial_exit",
    25: "partial_exit_requires_reset",
    26: "position_exposure_cap",
    27: "position_exposure_cap_requires_reset",
}
ACCOUNT_COLUMNS = [
    "equity", "free_cash", "isolated_collateral", "unrealized_pnl",
    "realized_pnl", "funding_pnl", "fees_paid", "liquidation_fees",
    "insurance_credit", "gross_notional",
]


@njit(cache=True)
def _append_event(records, count, values, max_records):
    if count == len(records):
        if count >= max_records:
            raise ValueError("Numba futures max_records exceeded; no records were silently discarded")
        replacement = np.empty((min(max_records, max(1, len(records) * 2)), 18))
        replacement[:count] = records[:count]
        records = replacement
    for field in range(18):
        records[count, field] = values[field]
    return records, count + 1


@njit(cache=True)
def _cancel_event(records, count, bar, market, trade_id, requested_quantity, phase, reason, max_records):
    return _append_event(records, count,
        (float(bar), float(market), float(trade_id), 4.0, 0.0, 0.0, 0.0, 0.0,
         0.0, 0.0, 0.0, 0.0, float(phase), float(reason), 0.0, 0.0, 0.0,
         requested_quantity), max_records)


@njit(cache=True)
def _tier(notional, brackets, market):
    for tier in range(brackets.shape[1]):
        cap = brackets[market, tier, 0]
        if cap > 0 and notional <= cap:
            return tier
    return -1


@njit(cache=True)
def _maintenance(quantity, mark, brackets, market):
    notional = abs(quantity) * mark
    tier = _tier(notional, brackets, market)
    if tier < 0:
        raise ValueError("Held mark notional exceeds supplied maintenance brackets")
    return max(0.0, notional * brackets[market, tier, 1] - brackets[market, tier, 2])


@njit(cache=True)
def _open_liquidation_required(quantity, entry, collateral, mark, brackets, market):
    """Prove current-mark liquidation without inventing missing bracket rates."""
    position_equity = collateral + quantity * (mark - entry)
    # Supported maintenance is nonnegative, even when its exact rate is unknown.
    if position_equity <= 0:
        return True
    absolute = abs(quantity)
    notional = absolute * mark
    tier = _tier(notional, brackets, market)
    if tier >= 0:
        return position_equity <= max(0.0, notional * brackets[market, tier, 1] - brackets[market, tier, 2])
    if quantity < 0:
        # The mark is above every supplied cap. Short equity decreases with price;
        # supported maintenance is nondecreasing. A known breached boundary proves
        # liquidation now, and an opening fill has an observed execution price.
        for tier in range(brackets.shape[1]):
            cap, rate, deduction = brackets[market, tier, :3]
            if cap <= 0:
                break
            boundary_equity = collateral + quantity * (cap / absolute - entry)
            if boundary_equity <= max(0.0, cap * rate - deduction):
                return True
    raise ValueError("Held mark notional exceeds supplied maintenance brackets; liquidation is not established by known rules")


@njit(cache=True)
def _liquidation_price(quantity, entry, collateral, brackets, market):
    absolute = abs(quantity)
    side = 1.0 if quantity > 0 else -1.0
    lower = 0.0
    previous_notional = 0.0
    for tier in range(brackets.shape[1]):
        cap, rate, deduction = brackets[market, tier, :3]
        if cap <= 0:
            break
        candidate = (side * absolute * entry - collateral - deduction) / (absolute * (side - rate))
        notional = candidate * absolute
        if candidate <= 0:
            if side > 0:
                return 0.0
        elif lower <= notional <= cap:
            return candidate
        elif notional < lower < previous_notional:
            # Adjacent formulas can straddle their shared boundary by roundoff.
            # Repair only that gap; never extend the final supplied bracket.
            tolerance = 4 * abs(np.spacing(lower))
            if max(previous_notional - lower, lower - notional) <= tolerance:
                return lower / absolute
        previous_notional = notional
        lower = cap
    raise ValueError("Liquidation boundary lies outside supplied maintenance brackets")


@njit(cache=True)
def _execution_price(reference, side, slippage, tick):
    if slippage == 0:
        return reference
    raw = reference * (1.0 + side * slippage)
    scaled = raw / tick
    if not np.isfinite(scaled) or scaled <= 0 or scaled > 2 ** 53 - 1:
        raise ValueError("Slippage price is outside the positive, exact integer tick range")
    # Multiplication/division can move an exact tick boundary by a few float units.
    # Snap only within two ULPs; genuine fractional ticks still round adversely.
    nearest = np.rint(scaled)
    if abs(scaled - nearest) <= 2 * abs(np.spacing(scaled)):
        scaled = nearest
    price = (math.ceil(scaled) if side > 0 else math.floor(scaled)) * tick
    if not np.isfinite(price) or price <= 0:
        raise ValueError("Slippage-adjusted execution price must be positive; check price_tick")
    return price


@njit(cache=True)
def _margin_field(market, lots, entry, collateral, steps, leverage, cross):
    """Isolated: own collateral. Cross: entry-price initial margin, a reporting basis only."""
    if cross:
        return abs(lots[market]) * steps[market] * entry[market] / leverage[market]
    return collateral[market]


@njit(cache=True)
def _maintenance_bounds(quantity, mark, brackets, market):
    """(lower, upper, exact) maintenance for a held cross position.

    Inside the supplied brackets both bounds are the exact requirement. Beyond the
    last cap the rate is unknown: maintenance is nondecreasing, so the last
    supplied requirement is a lower bound, and it never exceeds the notional
    (a maintenance rate stays below the 1x initial margin rate of 100%).
    """
    notional = abs(quantity) * mark
    tier = _tier(notional, brackets, market)
    if tier >= 0:
        value = max(0.0, notional * brackets[market, tier, 1] - brackets[market, tier, 2])
        return value, value, True
    lower = 0.0
    for row in range(brackets.shape[1]):
        cap = brackets[market, row, 0]
        if cap <= 0:
            break
        lower = max(lower, cap * brackets[market, row, 1] - brackets[market, row, 2])
    return lower, notional, False


@njit(cache=True)
def _cross_liquidation_required(bar, lots, entry, steps, marks, brackets, book, cross):
    """Margin balance <= total maintenance of all cross positions at the opening mark.

    For notionals beyond the supplied brackets only proven outcomes are used:
    liquidation when the balance is at or below the lower bound, no liquidation
    when it exceeds the upper bound; anything between is an error.
    """
    balance = book[0]
    lower = 0.0
    upper = 0.0
    held = False
    for market in range(len(lots)):
        if not cross[market] or lots[market] == 0:
            continue
        held = True
        quantity = lots[market] * steps[market]
        mark = marks[bar, market]
        balance += quantity * (mark - entry[market])
        low, high, _ = _maintenance_bounds(quantity, mark, brackets, market)
        lower += low
        upper += high
    if not held:
        return False  # A flat negative wallet is a deficit/bankruptcy, not a liquidation.
    if balance <= lower:
        return True
    if balance > upper:
        return False
    raise ValueError("Held mark notional exceeds supplied maintenance brackets; liquidation is not established by known rules")


@njit(cache=True)
def _settle_cross_deficit(book, lots, cross, records, first, count, cover_deficit):
    """Cover a negative wallet once no cross position remains.

    The credit is split across the full closes recorded since `first`, in
    proportion to each close's net loss (notional when none lost), so the
    attribution does not depend on market column order.
    """
    if book[0] >= 0:
        return
    for market in range(len(lots)):
        if cross[market] and lots[market] != 0:
            return  # A negative wallet is valid while cross positions remain.
    deficit = -book[0]
    losses = 0.0
    notional = 0.0
    eligible = 0
    for row in range(first, count):
        if records[row, 3] != 1.0 or records[row, 14] != 1.0 or not cross[int(records[row, 1])]:
            continue
        eligible += 1
        losses += max(0.0, records[row, 6] + records[row, 10] - records[row, 7])
        notional += abs(records[row, 4]) * records[row, 5]
    roundoff = 8 * np.finfo(np.float64).eps * (notional + deficit)
    if not cover_deficit and deficit > roundoff:
        raise ValueError(
            "Cross account deficit; negative_margin_policy=error. "
            "Select insurance_cover to model a zero-return bankrupt close."
        )
    if eligible == 0:
        raise ValueError("Negative cross wallet without a recorded closing fill")
    remaining = deficit
    seen = 0
    for row in range(first, count):
        if records[row, 3] != 1.0 or records[row, 14] != 1.0 or not cross[int(records[row, 1])]:
            continue
        seen += 1
        if seen == eligible:
            share = remaining
        elif losses > 0:
            share = deficit * max(0.0, records[row, 6] + records[row, 10] - records[row, 7]) / losses
        else:
            share = deficit * abs(records[row, 4]) * records[row, 5] / notional
        records[row, 11] += share
        remaining -= share
    # As for an isolated bankrupt close, the covered wallet is exactly zero.
    book[5] += deficit
    book[0] = 0.0


@njit(cache=True)
def _fill(
    market, delta_lots, price, bar, phase, reason, lots, entry, collateral,
    active_id, book, steps, leverage, fees, liquidation_fees, cover_deficit,
    records, count, max_records, opened_at=None, cross=False,
):
    """Fill an increase or reduction; reversal is two separate calls.

    Cross positions hold no own collateral: fills move only PnL and costs
    through the shared wallet. An account deficit is settled by the caller.
    """
    old_lots = lots[market]
    amount = abs(delta_lots) * steps[market]
    signed_amount = delta_lots * steps[market]
    commission = amount * price * fees
    realized = 0.0
    liquidation_fee = 0.0
    insurance = 0.0
    increasing = old_lots == 0 or (old_lots > 0) == (delta_lots > 0)
    if increasing:
        if old_lots == 0:
            book[6] += 1
            active_id[market] = int(book[6])
            if opened_at is not None and opened_at.size:
                opened_at[market] = bar
        old_amount = abs(old_lots) * steps[market]
        entry[market] = (old_amount * entry[market] + amount * price) / (old_amount + amount)
        if cross:
            book[0] -= commission
        else:
            margin = amount * price / leverage[market]
            collateral[market] += margin
            book[0] -= margin + commission
    elif cross:
        if abs(delta_lots) > abs(old_lots):
            raise ValueError("Internal reduction exceeds current position")
        realized = (1.0 if old_lots > 0 else -1.0) * amount * (price - entry[market])
        liquidation_fee = amount * price * liquidation_fees[market] if reason == 4 else 0.0
        book[0] += realized - commission - liquidation_fee
        book[1] += realized
    else:
        if abs(delta_lots) > abs(old_lots):
            raise ValueError("Internal reduction exceeds current position")
        fraction = abs(delta_lots) / abs(old_lots)
        released = collateral[market] * fraction
        realized = (1.0 if old_lots > 0 else -1.0) * amount * (price - entry[market])
        liquidation_fee = amount * price * liquidation_fees[market] if reason == 4 else 0.0
        returned = released + realized - commission - liquidation_fee
        remaining_margin = collateral[market] - released
        if returned < 0:
            if abs(delta_lots) < abs(old_lots):
                # A partial close still has its own position collateral. Retain
                # the loss there, then recheck maintenance before any increases.
                remaining_margin += returned
                returned = 0.0
            else:
                # Only a fully closed position can receive modeled deficit
                # coverage. Keep raw realized PnL and report the credit separately.
                roundoff = 8 * np.finfo(np.float64).eps * (
                    abs(released) + amount * abs(price) + amount * abs(entry[market]) + commission + liquidation_fee
                )
                if not cover_deficit and returned < -roundoff:
                    if reason == 4:
                        raise ValueError(
                            "Isolated liquidation deficit; negative_margin_policy=error. "
                            "Select insurance_cover to model a zero-return bankrupt close."
                        )
                    raise ValueError(
                        "Isolated close deficit; negative_margin_policy=error. "
                        "Select insurance_cover to model a zero-return bankrupt close."
                    )
                insurance = -returned
        book[0] += returned + insurance
        collateral[market] = remaining_margin
        book[1] += realized
    book[2] += commission
    book[4] += liquidation_fee
    book[5] += insurance
    lots[market] += delta_lots
    closed = lots[market] == 0
    records, count = _append_event(
        records, count,
        (float(bar), float(market), float(active_id[market]), 1.0,
         signed_amount, price, commission, realized,
         _margin_field(market, lots, entry, collateral, steps, leverage, cross), 0.0,
         liquidation_fee, insurance, float(phase), float(reason), 1.0 if closed else 0.0,
         1.0 if increasing else 0.0, lots[market] * steps[market], 0.0),
        max_records,
    )
    if closed:
        collateral[market] = 0.0
        entry[market] = 0.0
        active_id[market] = 0
        if opened_at is not None and opened_at.size:
            opened_at[market] = -1
    return records, count


@njit(cache=True)
def _settle_funding(bar, lots, steps, marks, funding, collateral, active_id, book, records, count, max_records,
                    entry, leverage, cross):
    """Simultaneous funding: receipts first, then payments in canonical market order.

    Isolated payments use free cash, then the position's own collateral. Cross
    payments always move the shared wallet, which may turn negative while
    cross positions remain; the opening risk check follows immediately.
    """
    for receiving in range(2):
        for market in range(len(lots)):
            if lots[market] == 0 or funding[bar, market] == 0:
                continue
            payment = -lots[market] * steps[market] * marks[bar, market] * funding[bar, market]
            if (payment > 0) != (receiving == 0):
                continue
            if payment > 0 or cross[market]:
                book[0] += payment
            else:
                from_cash = min(max(book[0], 0.0), -payment)
                book[0] -= from_cash
                collateral[market] -= -payment - from_cash
            book[3] += payment
            records, count = _append_event(
                records, count,
                (float(bar), float(market), float(active_id[market]), 2.0, 0.0,
                 marks[bar, market], 0.0, 0.0,
                 _margin_field(market, lots, entry, collateral, steps, leverage, cross[market]), payment,
                 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, lots[market] * steps[market], 0.0),
                max_records,
            )
    return records, count


@njit(cache=True)
def _open_risk_pass(
    bar, phase, opening, marks, lots, entry, collateral, active_id, book, steps, ticks,
    leverage, brackets, fees, slippage, liquidation_fees, cover_deficit, closed_at_open,
    requested, pending, records, count, max_records, opened_at, cross, cross_any,
):
    """Liquidate positions proven at risk on the current opening mark.

    Cross: when the shared account breaches maintenance, every cross position is
    closed and every cross request (open order) is cancelled; cross markets accept
    no further orders on this open. The caller settles any resulting deficit.
    """
    if cross_any and _cross_liquidation_required(bar, lots, entry, steps, marks, brackets, book, cross):
        for market in range(len(lots)):
            if not cross[market]:
                continue
            if lots[market] != 0:
                price = _execution_price(opening[bar, market], -np.sign(lots[market]), slippage, ticks[market])
                records, count = _fill(
                    market, -lots[market], price, bar, phase, 4, lots, entry, collateral,
                    active_id, book, steps, leverage, fees, liquidation_fees, cover_deficit,
                    records, count, max_records, opened_at, True,
                )
            closed_at_open[market] = True
            if requested[market]:
                book[8] += 1
                records, count = _cancel_event(records, count, bar, market, 0,
                    pending[market] * steps[market], phase, 19, max_records)
            requested[market] = False
    for market in range(len(lots)):
        if lots[market] == 0 or cross[market]:
            continue
        quantity = lots[market] * steps[market]
        if _open_liquidation_required(quantity, entry[market], collateral[market], marks[bar, market], brackets, market):
            price = _execution_price(opening[bar, market], -np.sign(quantity), slippage, ticks[market])
            records, count = _fill(
                market, -lots[market], price, bar, phase, 4, lots, entry, collateral,
                active_id, book, steps, leverage, fees, liquidation_fees, cover_deficit,
                records, count, max_records, opened_at,
            )
            closed_at_open[market] = True
            if requested[market]:
                book[8] += 1
                records, count = _cancel_event(records, count, bar, market, 0,
                    pending[market] * steps[market], phase, 19, max_records)
            requested[market] = False
    return records, count


@njit(cache=True)
def _cross_entry_rejection(market, bar, amount, price, lots, pending, entry, steps, marks,
                           brackets, leverage, fees, book, cross):
    """Binance-style available balance and post-fill maintenance for a cross increase.

    available = max(0, wallet + sum cross UPNL - sum cross initial margin), with
    initial margin = mark notional / leverage. The order needs its own initial
    margin at the fill price plus the opening fee. After the fill, the account
    margin balance must stay above the total maintenance of all cross positions.
    """
    balance = book[0]
    initial_margin = 0.0
    after_balance = book[0] - amount * price * fees
    after_maintenance = 0.0
    after_upper = 0.0
    old_amount = abs(lots[market]) * steps[market]
    projected_entry = (old_amount * entry[market] + amount * price) / (old_amount + amount)
    projected_quantity = pending[market] * steps[market]
    for other in range(len(lots)):
        if other == market:
            continue
        if not cross[other] or lots[other] == 0:
            continue
        quantity = lots[other] * steps[other]
        mark = marks[bar, other]
        pnl = quantity * (mark - entry[other])
        balance += pnl
        after_balance += pnl
        initial_margin += abs(quantity) * mark / leverage[other]
        # Another held position may have grown beyond its brackets through price moves.
        low, high, _ = _maintenance_bounds(quantity, mark, brackets, other)
        after_maintenance += low
        after_upper += high
    mark = marks[bar, market]
    if lots[market] != 0:
        quantity = lots[market] * steps[market]
        balance += quantity * (mark - entry[market])
        initial_margin += abs(quantity) * mark / leverage[market]
    after_balance += projected_quantity * (mark - projected_entry)
    # The increased position itself passed the bracket check, so its requirement is exact.
    projected = _maintenance(projected_quantity, mark, brackets, market)
    after_maintenance += projected
    after_upper += projected
    available = max(0.0, balance - initial_margin)
    if amount * price * (1.0 / leverage[market] + fees) > available + 1e-10:
        return 13
    if after_balance <= after_maintenance:
        return 17
    if after_balance <= after_upper:
        raise ValueError("Held mark notional exceeds supplied maintenance brackets; entry maintenance is not established by known rules")
    return 0


@njit(cache=True)
def _entry_rejection(market, bar, amount, price, lots, pending, entry, collateral, steps, marks,
                     brackets, leverage, fees, book, cross, cross_any):
    """Risk and margin checks for an increase; 0 means accepted."""
    projected_amount = abs(pending[market]) * steps[market]
    tier = _tier(projected_amount * marks[bar, market], brackets, market)
    if tier < 0:
        return 14
    if leverage[market] > brackets[market, tier, 3]:
        return 15
    if cross_any:
        return _cross_entry_rejection(market, bar, amount, price, lots, pending, entry, steps, marks,
                                      brackets, leverage, fees, book, cross)
    if amount * price * (1.0 / leverage[market] + fees) > book[0] + 1e-10:
        return 13
    old_amount = abs(lots[market]) * steps[market]
    projected_entry = (old_amount * entry[market] + amount * price) / (old_amount + amount)
    projected_margin = collateral[market] + amount * price / leverage[market]
    projected_quantity = pending[market] * steps[market]
    if projected_margin + projected_quantity * (marks[bar, market] - projected_entry) <= _maintenance(
        projected_quantity, marks[bar, market], brackets, market,
    ):
        return 17
    return 0


@njit(cache=True)
def _snapshot(initial, book, lots, entry, collateral, steps, marks, cross_any=False):
    margin = 0.0
    unrealized = 0.0
    gross = 0.0
    for market in range(len(lots)):
        margin += collateral[market]
        if lots[market] != 0:
            quantity = lots[market] * steps[market]
            unrealized += quantity * (marks[market] - entry[market])
            gross += abs(quantity) * marks[market]
    equity = book[0] + margin + unrealized
    expected = initial + book[1] + unrealized + book[3] - book[2] - book[4] + book[5]
    tolerance = 1e-7 + 1e-10 * max(1.0, abs(equity), abs(expected))
    if not np.isfinite(equity) or not np.isfinite(expected) or abs(equity - expected) > tolerance:
        raise ValueError("Numba futures account reconciliation failed")
    # A cross wallet may be negative while positions keep margin balance above maintenance.
    if book[0] < -tolerance and not (cross_any and np.any(lots != 0)):
        raise ValueError("Negative free cash after settlement; unsupported account deficit")
    return np.array([
        equity, book[0], margin, unrealized, book[1], book[3],
        book[2], book[4], book[5], gross,
    ])


@njit(cache=True)
def _order_base(opening, execution_prices, bar, market):
    """Fill base price of strategy orders: the bar open, or the configured delayed execution price."""
    if execution_prices is None:
        return opening[bar, market]
    return execution_prices[bar, market]


@njit(cache=True, nogil=True)
def _simulate(
    opening, marks, mark_high, mark_low, targets, available, funding,
    steps, ticks, minimum_qty, minimum_notional, leverage, brackets,
    liquidation_fees, initial, fees, slippage, rebalance_tolerance,
    intrabar, cover_deficit, max_records, observed_end_bars=None, end_reasons=None,
    max_holding_bars=0,
    partial_signals=None, partial_resets=None, partial_fraction=None, partial_side=None, partial_lock_sides=None,
    exposure_triggers=None, exposure_targets=None, exposure_resets=None,
    cross_markets=None, execution_prices=None,
):
    bars, markets = opening.shape
    # Per-market margin mode; the Python layer currently accepts all-isolated or all-cross.
    cross = np.zeros(markets, dtype=np.bool_)
    if cross_markets is not None:
        cross[:] = cross_markets
    cross_any = np.any(cross)
    if cross_any and intrabar:
        raise ValueError("Cross margin supports liquidation_model=mark_open only")
    deficit_from = 0
    lots = np.zeros(markets, dtype=np.int64)
    entry = np.zeros(markets)
    collateral = np.zeros(markets)
    active_id = np.zeros(markets, dtype=np.int64)
    pending = np.zeros(markets, dtype=np.int64)
    requested = np.zeros(markets, dtype=np.bool_)
    last_rejection = np.zeros(markets, dtype=np.int64)
    # Disabled runs allocate no per-market timer state. Age starts on a fill,
    # never on a rejected request, and survives partial changes of quantity.
    opened_at = np.full(markets if max_holding_bars > 0 else 0, -1, dtype=np.int64)
    reset_required = np.zeros(markets if max_holding_bars > 0 else 0, dtype=np.bool_)
    partial_rules = 0 if partial_fraction is None else len(partial_fraction)
    partial_done = np.zeros((partial_rules, markets), dtype=np.bool_)
    partial_closed_sides = np.zeros(markets if partial_rules else 0, dtype=np.int8)
    exposure_enabled = exposure_triggers is not None and len(exposure_triggers) > 0
    exposure_locks = np.zeros(markets if exposure_enabled else 0, dtype=np.int8)
    exposure_attempt_bar = np.full(markets if exposure_enabled else 0, -1, dtype=np.int64)
    exposure_rejections = np.zeros(markets if exposure_enabled else 0, dtype=np.int8)
    book = np.zeros(9)  # cash, realized, fees, funding, liquidation fees, insurance, id, attempts, cancellations
    book[0] = initial
    account = np.zeros((bars, 10))
    records = np.empty((min(256, max_records), 18))
    count = 0
    bankrupt_bar = -1
    has_observed_ends = observed_end_bars is not None and np.any(observed_end_bars >= 0)

    for bar in range(bars):
        if exposure_enabled and exposure_resets[bar]:
            exposure_locks[:] = 0
            exposure_rejections[:] = 0
        for rule in range(partial_rules):
            if partial_resets[rule, bar]:
                partial_done[rule, :] = False
        closed_at_open = np.zeros(markets, dtype=np.bool_)
        for market in range(markets):
            if lots[market] and not available[bar, market]:
                raise ValueError("Missing execution or mark price for a held position")
        records, count = _settle_funding(bar, lots, steps, marks, funding, collateral, active_id, book,
                                         records, count, max_records, entry, leverage, cross)
        records, count = _open_risk_pass(
            bar, 0, opening, marks, lots, entry, collateral, active_id, book, steps, ticks,
            leverage, brackets, fees, slippage, liquidation_fees, cover_deficit, closed_at_open,
            requested, pending, records, count, max_records, opened_at, cross, cross_any,
        )
        # Research boundary exits reuse ordinary fill accounting. A known
        # termination also cancels requests on the final evaluation bar.
        if has_observed_ends:
            for market in range(markets):
                if observed_end_bars[market] != bar:
                    continue
                reason = 20 if end_reasons is None else end_reasons[market]
                if bar == bars - 1 and reason == 20:
                    continue  # Preserve the existing unknown-history final exit.
                if requested[market]:
                    book[8] += 1
                    records, count = _cancel_event(records, count, bar, market, active_id[market],
                        pending[market] * steps[market], 2, reason, max_records)
                requested[market] = False
                if lots[market]:
                    price = _execution_price(opening[bar, market], -np.sign(lots[market]), slippage, ticks[market])
                    records, count = _fill(
                        market, -lots[market], price, bar, 2, reason, lots, entry, collateral,
                        active_id, book, steps, leverage, fees, liquidation_fees, cover_deficit,
                        records, count, max_records, opened_at, cross[market],
                    )
        if cross_any:
            _settle_cross_deficit(book, lots, cross, records, deficit_from, count, cover_deficit)
            deficit_from = count
        snapshot = _snapshot(initial, book, lots, entry, collateral, steps, marks[bar], cross_any)
        account[bar] = snapshot
        if snapshot[0] <= 0:
            if np.any(lots != 0):
                raise ValueError("Non-positive equity with unliquidated positions")
            bankrupt_bar = bar
            break
        # Use the same pre-order equity snapshot as ordinary target requests.
        # Funding, opening liquidation and observed-history exits take priority.
        # Every timed close releases collateral before any new market can enter.
        if max_holding_bars > 0:
            for market in range(markets):
                if lots[market] == 0 or bar - opened_at[market] < max_holding_bars:
                    continue
                if requested[market]:
                    book[8] += 1
                    records, count = _cancel_event(records, count, bar, market, active_id[market],
                        pending[market] * steps[market], 0, 22, max_records)
                requested[market] = False
                price = _execution_price(_order_base(opening, execution_prices, bar, market), -np.sign(lots[market]),
                                         slippage, ticks[market])
                records, count = _fill(
                    market, -lots[market], price, bar, 0, 22, lots, entry, collateral,
                    active_id, book, steps, leverage, fees, liquidation_fees, cover_deficit,
                    records, count, max_records, opened_at, cross[market],
                )
                closed_at_open[market] = True
                reset_required[market] = True
                last_rejection[market] = 0
        if bar == bars - 1:
            for market in range(markets):
                if lots[market]:
                    price = _execution_price(opening[bar, market], -np.sign(lots[market]), slippage, ticks[market])
                    records, count = _fill(
                        market, -lots[market], price, bar, 2, 5, lots, entry, collateral,
                        active_id, book, steps, leverage, fees, liquidation_fees, cover_deficit,
                        records, count, max_records, opened_at, cross[market],
                    )
            if cross_any:
                _settle_cross_deficit(book, lots, cross, records, deficit_from, count, cover_deficit)
                deficit_from = count
            account[bar] = _snapshot(initial, book, lots, entry, collateral, steps, marks[bar], cross_any)
            if account[bar, 0] <= 0:
                bankrupt_bar = bar
            break

        # Optional reduce-only requests use actual lots, never a target-percent
        # approximation. Flat/time-exited/liquidated positions cannot be reopened.
        # A zero target is a full exit and takes priority over a partial exit.
        if partial_rules:
            for market in range(markets):
                partial_closed_sides[market] = 0
                if lots[market] == 0 or closed_at_open[market] or targets[bar, market] == 0:
                    continue
                rule = -1
                for candidate in range(partial_rules):
                    if (not partial_done[candidate, market] and partial_signals[candidate, bar, market]
                            and (partial_side[candidate] == 0 or np.sign(lots[market]) == partial_side[candidate])):
                        rule = candidate
                        break
                if rule < 0:
                    continue
                partial_done[rule, market] = True  # One attempt per reset period, even if too small.
                if requested[market]:
                    book[8] += 1
                    records, count = _cancel_event(records, count, bar, market, active_id[market],
                        pending[market] * steps[market], 0, 24, max_records)
                requested[market] = False
                last_rejection[market] = 0
                close_lots = int(math.floor(np.nextafter(abs(lots[market]) * partial_fraction[rule], np.inf)))
                delta_lots = -close_lots if lots[market] > 0 else close_lots
                price = _execution_price(_order_base(opening, execution_prices, bar, market), -np.sign(lots[market]),
                                         slippage, ticks[market])
                amount = close_lots * steps[market]
                full_close = close_lots == abs(lots[market])
                rejection = 10 if close_lots == 0 else 0
                if not rejection and not full_close:
                    if amount + 1e-12 < minimum_qty[market]:
                        rejection = 11
                    elif amount * price + 1e-10 < minimum_notional[market]:
                        rejection = 12
                if rejection:
                    book[7] += 1
                    book[8] += 1
                    records, count = _append_event(records, count,
                        (float(bar), float(market), float(active_id[market]), 3.0,
                         delta_lots * steps[market], price, 0.0, 0.0, collateral[market],
                         0.0, 0.0, 0.0, 0.0, float(rejection), 0.0, 0.0,
                         lots[market] * steps[market], (lots[market] + delta_lots) * steps[market]),
                        max_records)
                else:
                    if full_close:
                        # _fill clears the position. Retain its direction for
                        # this open so a full trim cannot bypass reversal checks.
                        partial_closed_sides[market] = 1 if lots[market] > 0 else -1
                    records, count = _fill(
                        market, delta_lots, price, bar, 0, 24, lots, entry, collateral,
                        active_id, book, steps, leverage, fees, liquidation_fees, cover_deficit,
                        records, count, max_records, opened_at, cross[market],
                    )

        # Observe only opening marks and one common pre-order equity snapshot.
        # Existing exits take priority; returned cash follows ordinary _fill rules.
        if exposure_enabled:
            for market in range(markets):
                if lots[market] == 0 or closed_at_open[market] or targets[bar, market] == 0:
                    continue
                side = 0 if lots[market] > 0 else 1
                trigger = exposure_triggers[side]
                if trigger <= 0:
                    continue
                exposure = abs(lots[market]) * steps[market] * marks[bar, market] / snapshot[0]
                if exposure <= trigger + 1e-12:
                    continue
                direction = 1 if lots[market] > 0 else -1
                exposure_locks[market] = direction
                exposure_attempt_bar[market] = bar
                if requested[market]:
                    book[8] += 1
                    records, count = _cancel_event(records, count, bar, market, active_id[market],
                        pending[market] * steps[market], 0, 26, max_records)
                requested[market] = False
                raw_keep = exposure_targets[side] * snapshot[0] / marks[bar, market] / steps[market]
                keep_lots = int(math.floor(np.nextafter(raw_keep, np.inf)))
                close_lots = max(0, abs(lots[market]) - keep_lots)
                delta_lots = -direction * close_lots
                price = _execution_price(_order_base(opening, execution_prices, bar, market), -direction,
                                         slippage, ticks[market])
                amount = close_lots * steps[market]
                full_close = close_lots == abs(lots[market])
                rejection = 10 if close_lots == 0 else 0
                if not rejection and not full_close:
                    if amount + 1e-12 < minimum_qty[market]:
                        rejection = 11
                    elif amount * price + 1e-10 < minimum_notional[market]:
                        rejection = 12
                if rejection:
                    book[7] += 1
                    book[8] += 1
                    if exposure_rejections[market] != rejection:
                        records, count = _append_event(records, count,
                            (float(bar), float(market), float(active_id[market]), 3.0,
                             delta_lots * steps[market], price, 0.0, 0.0, collateral[market],
                             0.0, 0.0, 0.0, 0.0, float(rejection), 0.0, 0.0,
                             lots[market] * steps[market], direction * keep_lots * steps[market]), max_records)
                        exposure_rejections[market] = rejection
                else:
                    records, count = _fill(
                        market, delta_lots, price, bar, 0, 26, lots, entry, collateral,
                        active_id, book, steps, leverage, fees, liquidation_fees, cover_deficit,
                        records, count, max_records, opened_at, cross[market],
                    )
                    last_rejection[market] = 0
                    exposure_rejections[market] = 0

        for market in range(markets):
            if has_observed_ends and observed_end_bars[market] == bar:
                continue
            weight = targets[bar, market]
            if max_holding_bars > 0 and reset_required[market] and not np.isnan(weight):
                if weight == 0:
                    reset_required[market] = False
                    last_rejection[market] = 0
                else:
                    # Dense targets, portfolio-wide change_only rows and a sign
                    # change are not proof that this market's signal went flat.
                    book[8] += 1
                    if last_rejection[market] != 23:
                        records, count = _cancel_event(records, count, bar, market, 0,
                            weight * snapshot[0] / opening[bar, market], 0, 23, max_records)
                        last_rejection[market] = 23
                    continue
            if np.isnan(weight) or closed_at_open[market]:
                continue
            target_lots = 0
            if weight != 0:
                if not available[bar, market]:
                    raise ValueError("Nonzero target outside available market data")
                raw_lots = abs(weight) * snapshot[0] / opening[bar, market] / steps[market]
                if raw_lots > 9e15:
                    raise ValueError("Requested quantity exceeds exact integer lot range")
                target_lots = int(math.floor(np.nextafter(raw_lots, np.inf)))
            if exposure_enabled and exposure_locks[market] and weight != 0:
                scope = exposure_locks[market]
                affects_request = (np.sign(lots[market]) == scope or np.sign(weight) == scope
                                   or exposure_attempt_bar[market] == bar)
                same_direction = lots[market] != 0 and (weight > 0) == (lots[market] > 0)
                if affects_request and (not same_direction or target_lots > abs(lots[market])):
                    book[8] += 1
                    if last_rejection[market] != 27:
                        records, count = _cancel_event(records, count, bar, market, active_id[market],
                            weight * snapshot[0] / opening[bar, market], 0, 27, max_records)
                        last_rejection[market] = 27
                    continue
            if partial_rules and weight != 0:
                # Compare actual lot quantities, not weights. Additional
                # same-side reductions are safe; increases/reversals/reentry
                # would undo the exit. Do not replace a pending safe reduction
                # when rejecting such a request.
                blocked = False
                for rule in range(partial_rules):
                    if not partial_done[rule, market]:
                        continue
                    scope = partial_lock_sides[rule]
                    # Flat old-style settings retain their historical market
                    # lock. New per-side settings do not lock the other side
                    # after a full exit on an earlier bar, but still block a
                    # direct reversal, including one following a full trim now.
                    affects_request = (scope == 0 or np.sign(lots[market]) == scope
                                       or partial_closed_sides[market] == scope or np.sign(weight) == scope)
                    same_direction = lots[market] != 0 and (weight > 0) == (lots[market] > 0)
                    if affects_request and (not same_direction or target_lots > abs(lots[market])):
                        blocked = True
                        break
                if blocked:
                    book[8] += 1
                    if last_rejection[market] != 25:
                        records, count = _cancel_event(records, count, bar, market, active_id[market],
                            weight * snapshot[0] / opening[bar, market], 0, 25, max_records)
                        last_rejection[market] = 25
                    continue
            if requested[market]:
                book[8] += 1
                records, count = _cancel_event(records, count, bar, market, active_id[market],
                    pending[market] * steps[market], 0, 18, max_records)
            last_rejection[market] = 0
            if not available[bar, market]:
                if weight != 0:
                    raise ValueError("Nonzero target outside available market data")
                requested[market] = False
                continue
            pending[market] = target_lots if weight >= 0 else -target_lots
            requested[market] = True
            if weight != 0 and target_lots == 0:
                book[7] += 1
                book[8] += 1
                requested[market] = False
                records, count = _append_event(
                    records, count,
                    (float(bar), float(market), float(active_id[market]), 3.0, 0.0,
                     opening[bar, market], 0.0, 0.0, collateral[market], 0.0,
                     0.0, 0.0, 0.0, 10.0, 0.0, 0.0, lots[market] * steps[market],
                     weight * snapshot[0] / opening[bar, market]),
                    max_records,
                )
        # Phase 0: release collateral across every market before any increase.
        # Phase 1: increases use a fixed canonical symbol order, never dataframe column order.
        for phase in range(2):
            for market in range(markets):
                if not requested[market] or closed_at_open[market]:
                    continue
                if not available[bar, market]:
                    # A pending entry must not consume absent prices after a market's history ends.
                    requested[market] = False
                    book[8] += 1
                    records, count = _append_event(
                        records, count,
                        (float(bar), float(market), 0.0, 4.0, 0.0, 0.0, 0.0, 0.0,
                         0.0, 0.0, 0.0, 0.0, 0.0, 16.0, 0.0, 0.0, 0.0,
                         pending[market] * steps[market]), max_records,
                    )
                    continue
                difference = pending[market] - lots[market]
                same_side = lots[market] != 0 and pending[market] != 0 and (pending[market] > 0) == (lots[market] > 0)
                if difference == 0 or (
                    same_side
                    and abs(difference) * steps[market] * opening[bar, market] <= rebalance_tolerance
                ):
                    requested[market] = False
                    continue
                reduction = lots[market] != 0 and (
                    not same_side or abs(pending[market]) < abs(lots[market])
                )
                if reduction != (phase == 0):
                    continue
                delta_lots = difference
                if reduction and pending[market] != 0 and not same_side:
                    delta_lots = -lots[market]
                amount = abs(delta_lots) * steps[market]
                price = _execution_price(_order_base(opening, execution_prices, bar, market), np.sign(delta_lots),
                                         slippage, ticks[market])
                rejection = 0
                full_close = reduction and abs(delta_lots) == abs(lots[market])
                if not full_close and amount + 1e-12 < minimum_qty[market]:
                    rejection = 11
                elif not full_close and amount * price + 1e-10 < minimum_notional[market]:
                    rejection = 12
                elif not reduction:
                    rejection = _entry_rejection(market, bar, amount, price, lots, pending, entry, collateral,
                                                 steps, marks, brackets, leverage, fees, book, cross, cross_any)
                if rejection:
                    book[7] += 1
                    if last_rejection[market] != rejection:
                        records, count = _append_event(
                            records, count,
                            (float(bar), float(market), float(active_id[market]), 3.0,
                             delta_lots * steps[market], price, 0.0, 0.0, collateral[market],
                             0.0, 0.0, 0.0, 0.0, float(rejection), 0.0, 0.0,
                             lots[market] * steps[market], pending[market] * steps[market]),
                            max_records,
                        )
                        last_rejection[market] = rejection
                    continue
                reason = 3 if full_close else 2 if lots[market] != 0 else 1
                records, count = _fill(
                    market, delta_lots, price, bar, 0, reason, lots, entry, collateral,
                    active_id, book, steps, leverage, fees, liquidation_fees, cover_deficit,
                    records, count, max_records, opened_at, cross[market],
                )
                last_rejection[market] = 0
                if pending[market] == lots[market]:
                    requested[market] = False
            if phase == 0:
                # Reductions can consume the remaining position's collateral.
                # Use only the current mark, before cash is reused for increases.
                records, count = _open_risk_pass(
                    bar, 3, opening, marks, lots, entry, collateral, active_id, book, steps, ticks,
                    leverage, brackets, fees, slippage, liquidation_fees, cover_deficit, closed_at_open,
                    requested, pending, records, count, max_records, opened_at, cross, cross_any,
                )
                if cross_any:
                    # Settle before any increase can see the wallet.
                    _settle_cross_deficit(book, lots, cross, records, deficit_from, count, cover_deficit)
                    deficit_from = count
        if cross_any:
            _settle_cross_deficit(book, lots, cross, records, deficit_from, count, cover_deficit)
            deficit_from = count
        _snapshot(initial, book, lots, entry, collateral, steps, marks[bar], cross_any)
        if intrabar:
            for market in range(markets):
                if lots[market] == 0:
                    continue
                quantity = lots[market] * steps[market]
                adverse = mark_low[bar, market] if quantity > 0 else mark_high[bar, market]
                # Opening/entry checks already establish a covered live position.
                # Beyond the last short tier, an in-table liquidation boundary
                # is crossed first. The solver still fails if no covered root exists.
                beyond_short_brackets = quantity < 0 and _tier(abs(quantity) * adverse, brackets, market) < 0
                if beyond_short_brackets or collateral[market] + quantity * (adverse - entry[market]) <= _maintenance(
                    quantity, adverse, brackets, market,
                ):
                    boundary = _liquidation_price(quantity, entry[market], collateral[market], brackets, market)
                    if boundary <= 0:
                        raise ValueError("Non-positive intrabar liquidation boundary")
                    price = _execution_price(boundary, -np.sign(quantity), slippage, ticks[market])
                    records, count = _fill(
                        market, -lots[market], price, bar, 1, 4, lots, entry, collateral,
                        active_id, book, steps, leverage, fees, liquidation_fees, cover_deficit,
                        records, count, max_records, opened_at, cross[market],
                    )
                    if requested[market]:
                        book[8] += 1
                        records, count = _cancel_event(records, count, bar, market, 0,
                            pending[market] * steps[market], 1, 19, max_records)
                    requested[market] = False
    return account, records[:count], book, requested, bankrupt_bar


def _finite(value: Any, name: str, *, minimum: float = 0, strict: bool = False) -> float:
    if isinstance(value, (bool, str)) or not isinstance(value, (int, float, np.number)):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result) or (result <= minimum if strict else result < minimum):
        raise ValueError(f"{name} must be {'greater than' if strict else 'at least'} {minimum}")
    return result


def _read_frame(directory: Path, name: str, markets: list[str]) -> pd.DataFrame:
    path = directory / (name + ".parquet")
    frame = pd.read_parquet(path)
    frame.index = pd.to_datetime(frame.index, utc=True)
    if frame.index.has_duplicates or not frame.index.is_monotonic_increasing or frame.columns.has_duplicates:
        raise ValueError(f"Futures data must have unique sorted timestamps and columns: {path}")
    missing = set(markets) - set(frame.columns)
    if missing:
        raise ValueError(f"Missing markets in {path}: {sorted(missing)}")
    frame = frame[markets].astype(float)
    release_read_buffers()
    return frame


def _contract_arrays(settings: dict, markets: list[str]):
    if ("contracts" in settings) == ("contract_specs_json" in settings):
        raise ValueError("Specify exactly one of numba_futures.contracts or contract_specs_json")
    if "contracts" in settings:
        contracts = settings["contracts"]
        provenance = "inline"
    else:
        path = Path(settings["contract_specs_json"])
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        contracts = payload.get("contracts", payload)
        provenance = str(path)
    if not isinstance(contracts, dict) or any(m not in contracts for m in markets):
        raise ValueError("Explicit contract specs are required for every target market")
    required = {"amount_step", "price_tick", "min_qty", "min_notional", "maintenance_brackets", "liquidation_fee"}
    allowed = required | {"funding_interval_hours", "funding_schedule", "source", "as_of"}
    parsed = []
    maximum_brackets = 0
    leverage_setting = settings.get("leverage", 2)
    if isinstance(leverage_setting, dict) and set(leverage_setting) != set(markets):
        raise ValueError("Per-market leverage must specify exactly the target markets")
    for market in markets:
        contract = contracts[market]
        if not isinstance(contract, dict) or not required <= set(contract) or set(contract) - allowed:
            raise ValueError(f"Invalid or incomplete contract specs for {market}; required keys: {sorted(required)}")
        numeric = [
            _finite(contract["amount_step"], "amount_step", strict=True),
            _finite(contract["price_tick"], "price_tick", strict=True),
            _finite(contract["min_qty"], "min_qty"),
            _finite(contract["min_notional"], "min_notional"),
            _finite(leverage_setting[market] if isinstance(leverage_setting, dict) else leverage_setting, "leverage", minimum=1),
            _finite(contract["liquidation_fee"], "liquidation_fee"),
        ]
        if not numeric[4].is_integer() or numeric[5] >= 1:
            raise ValueError("Binance leverage must be an integer and liquidation_fee must be below 1")
        rows = contract["maintenance_brackets"]
        if not isinstance(rows, list) or not rows:
            raise ValueError("maintenance_brackets must be a nonempty list")
        previous_cap = 0.0
        previous_rate = 0.0
        previous_deduction = 0.0
        tiers = []
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"notional_cap", "maintenance_margin_rate", "maintenance_amount", "max_leverage"}:
                raise ValueError("Each maintenance bracket requires cap, rate, deduction and max_leverage")
            cap = _finite(row["notional_cap"], "notional_cap", strict=True)
            rate = _finite(row["maintenance_margin_rate"], "maintenance_margin_rate")
            deduction = _finite(row["maintenance_amount"], "maintenance_amount")
            max_leverage = _finite(row["max_leverage"], "max_leverage", minimum=1)
            if cap <= previous_cap or not previous_rate <= rate < 1 or not max_leverage.is_integer():
                raise ValueError("Maintenance caps/rates must increase, rate < 1, and max_leverage integer")
            if not math.isclose(previous_cap * rate - deduction, previous_cap * previous_rate - previous_deduction, abs_tol=1e-8, rel_tol=1e-10):
                raise ValueError("Maintenance brackets must be continuous at their boundaries")
            tiers.append([cap, rate, deduction, max_leverage])
            previous_cap, previous_rate, previous_deduction = cap, rate, deduction
        maximum_brackets = max(maximum_brackets, len(tiers))
        parsed.append((numeric, tiers))
    values = np.array([row[0] for row in parsed], dtype=np.float64)
    brackets = np.zeros((len(markets), maximum_brackets, 4))
    for market, (_, rows) in enumerate(parsed):
        brackets[market, :len(rows)] = rows
    snapshot = json.loads(json.dumps({market: contracts[market] for market in markets}, allow_nan=False))
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return values, brackets, snapshot, provenance, digest


def _trade_table(events: pd.DataFrame, leverage: np.ndarray, markets: list[str]) -> pd.DataFrame:
    columns = [
        "trade_id", "pair", "is_short", "open_date", "close_date", "open_rate", "close_rate",
        "amount", "stake_amount", "leverage", "profit_abs", "profit_ratio",
        "funding_fees", "fees_paid", "liquidation_fee", "insurance_credit", "exit_reason",
    ]
    fills = events.loc[events["kind"].eq(1)].copy()
    if fills.empty:
        return pd.DataFrame(columns=columns)
    fills["entry_amount"] = fills["amount"].abs().where(fills["entry_fill"].eq(1), 0.)
    fills["exit_amount"] = fills["amount"].abs().where(fills["entry_fill"].eq(0), 0.)
    fills["entry_notional"] = fills["entry_amount"] * fills["price"]
    fills["exit_notional"] = fills["exit_amount"] * fills["price"]
    groups = fills.groupby("trade_id", sort=False)
    first, last = groups.first(), groups.last()
    sums = groups[["entry_amount", "exit_amount", "entry_notional", "exit_notional", "fee",
                   "realized_pnl", "liquidation_fee", "insurance_credit"]].sum()
    if (last["full_close"].ne(1).any() or sums["entry_amount"].le(0).any()
            or not np.allclose(sums["entry_amount"], sums["exit_amount"], rtol=1e-12, atol=1e-12)):
        raise RuntimeError("Incomplete position episode in Numba futures records")
    funding = events.groupby("trade_id")["funding_pnl"].sum().reindex(sums.index, fill_value=0)
    margin = groups["position_margin"].max()
    profit = sums["realized_pnl"] + funding - sums["fee"] - sums["liquidation_fee"] + sums["insurance_credit"]
    result = pd.DataFrame({
        "trade_id": sums.index.astype(int), "pair": first["market"].map(dict(enumerate(markets))),
        "is_short": first["amount"].lt(0), "open_date": first["date_utc"], "close_date": last["date_utc"],
        "open_rate": sums["entry_notional"] / sums["entry_amount"],
        "close_rate": sums["exit_notional"] / sums["exit_amount"],
        "amount": sums["entry_amount"], "stake_amount": margin,
        "leverage": first["market"].map(dict(enumerate(leverage))),
        "profit_abs": profit, "profit_ratio": profit / margin.replace(0, np.nan),
        "funding_fees": funding, "fees_paid": sums["fee"], "liquidation_fee": sums["liquidation_fee"],
        "insurance_credit": sums["insurance_credit"], "exit_reason": last["reason"].map(REASONS),
    })
    return result[columns].reset_index(drop=True)


def _position_exposure_cap_config(settings: dict) -> dict | None:
    block = settings.get("position_exposure_cap")
    if block is None:
        return None
    if not isinstance(block, dict) or set(block) - {"long", "short", "reset_frequency"}:
        raise ValueError("position_exposure_cap must contain long, short and optional reset_frequency")
    frequency = block.get("reset_frequency", "weekly")
    if not isinstance(frequency, str) or not (
        frequency in {"daily", "weekly", "monthly"}
        or re.fullmatch(r"[1-9][0-9]*d(?:\+[1-9][0-9]*)?", frequency)
    ):
        raise ValueError(
            "position_exposure_cap.reset_frequency must be daily, weekly, monthly, positive Nd or Nd+K"
        )
    if "+" in frequency:
        from lib.weights_v2 import _rebalance_mask
        _rebalance_mask(pd.DatetimeIndex(["1970-01-05"]), frequency)  # Validates 1 <= K < N.
    result = {"reset_frequency": frequency}
    for side in ("long", "short"):
        rule = block.get(side)
        if rule is None:
            result[side] = None
            continue
        if not isinstance(rule, dict) or set(rule) != {"trigger", "reduce_to"}:
            raise ValueError(f"position_exposure_cap.{side} requires trigger and reduce_to")
        trigger = _finite(rule["trigger"], f"position_exposure_cap.{side}.trigger", strict=True)
        target = _finite(rule["reduce_to"], f"position_exposure_cap.{side}.reduce_to")
        if target >= trigger:
            raise ValueError(f"position_exposure_cap.{side}.reduce_to must be below trigger")
        result[side] = {"trigger": trigger, "reduce_to": target}
    return result if result["long"] is not None or result["short"] is not None else None


def _position_exposure_cap_inputs(prepared):
    config = _position_exposure_cap_config(prepared.settings)
    triggers = np.zeros(2 if config else 0, dtype=np.float64)
    targets = np.zeros_like(triggers)
    resets = np.empty(len(prepared.index) if config else 0, dtype=np.bool_)
    if config:
        from lib.weights_v2 import _rebalance_mask
        resets[:] = _rebalance_mask(prepared.index, config["reset_frequency"]).to_numpy(dtype=np.bool_)
        for i, side in enumerate(("long", "short")):
            if config[side] is not None:
                triggers[i] = config[side]["trigger"]
                targets[i] = config[side]["reduce_to"]
    for array in (triggers, targets, resets):
        array.setflags(write=False)
    return triggers, targets, resets


def _partial_exit_rule_config(block, *, side=None, path="partial_exit") -> dict:
    allowed = {"signal_feature", "fraction", "signal_lag", "side", "reset_frequency"}
    if side is not None:
        allowed.remove("side")
    if not isinstance(block, dict) or set(block) - allowed:
        raise ValueError(f"{path} must be an object with supported partial exit settings")
    name = block.get("signal_feature")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{path}.signal_feature must name a 0/1 feature")
    fraction = _finite(block.get("fraction"), f"{path}.fraction", strict=True)
    if fraction > 1:
        raise ValueError(f"{path}.fraction must be in (0, 1]")
    lag = block.get("signal_lag", 1)
    if type(lag) is not int or lag < 1:
        raise ValueError(f"{path}.signal_lag must be a positive integer; signals execute on later opens")
    side = block.get("side", "long") if side is None else side
    frequency = block.get("reset_frequency", "weekly")
    if side not in ("long", "short", "both"):
        raise ValueError(f"{path}.side must be long, short or both")
    if frequency not in ("daily", "weekly", "monthly"):
        raise ValueError(f"{path}.reset_frequency must be daily, weekly or monthly")
    return dict(signal_feature=name, fraction=fraction, signal_lag=lag, side=side, reset_frequency=frequency)


def _partial_exit_config(settings: dict) -> dict | None:
    block = settings.get("partial_exit")
    if block is None:
        return None
    if isinstance(block, dict) and ("long" in block or "short" in block):
        if set(block) - {"long", "short"}:
            raise ValueError("partial_exit cannot mix per-side and flat settings")
        return {side: None if rule is None else _partial_exit_rule_config(rule, side=side, path=f"partial_exit.{side}")
                for side, rule in block.items()}
    return _partial_exit_rule_config(block)


def _partial_exit_rules(config):
    """(rule, lock side): zero lock side preserves the old market-wide policy."""
    if config is None:
        return ()
    if "signal_feature" in config:
        return ((config, 0),)
    return tuple((config[side], direction) for side, direction in (("long", 1), ("short", -1))
                 if config.get(side) is not None)


def _partial_exit_delay(config: dict, delta: pd.Timedelta) -> pd.Timedelta:
    # Cross-period signals are intentionally ignored. Reject combinations that
    # cannot leave any signal in a reset period instead of silently doing nothing.
    shortest_period = pd.Timedelta(days={"daily": 1, "weekly": 7, "monthly": 28}[config["reset_frequency"]])
    if config["signal_lag"] >= shortest_period / delta:
        raise ValueError(
            "partial_exit.signal_lag must be shorter than the reset period "
            "(monthly uses the shortest month, 28 days); choose a longer reset_frequency or a shorter lag/timeframe"
        )
    return config["signal_lag"] * delta


def _partial_exit_signal_inputs(prepared, feature_frames, config):
    """Align closed-bar features by timestamps, before entering the numeric kernel."""
    delta = prepared.index[1] - prepared.index[0]
    delay = _partial_exit_delay(config, delta)
    name = config["signal_feature"]
    if feature_frames is None or name not in feature_frames:
        raise ValueError(f"partial_exit requires feature_frames containing {name}")
    frame = feature_frames[name]
    if (not isinstance(frame, pd.DataFrame) or frame.empty or frame.columns.has_duplicates
            or not set(prepared.markets) <= set(frame.columns)):
        raise ValueError("partial_exit signal must contain every execution market exactly once")
    source_index = pd.to_datetime(frame.index, utc=True)
    if source_index.hasnans or source_index.has_duplicates or not source_index.is_monotonic_increasing:
        raise ValueError("partial_exit feature timestamps must be ordered, unique and non-null")
    signal_index = prepared.index - delay
    within_history = signal_index >= source_index[0]
    if not signal_index[within_history].isin(source_index).all():
        raise ValueError("partial_exit feature timestamps are missing inside the evaluation history")
    # Relabel on a shallow view, then select only the execution rows/markets.
    values = frame.set_axis(source_index, copy=False).reindex(
        index=signal_index, columns=prepared.markets).to_numpy(dtype=float)
    if not (np.isnan(values) | (values == 0) | (values == 1)).all():
        raise ValueError("partial_exit signal must be 0, 1 or NaN (no signal)")
    from lib.weights_v2 import _rebalance_mask
    resets = _rebalance_mask(prepared.index, config["reset_frequency"]).to_numpy(dtype=np.bool_)
    # A previous period's close must not trim a newly reset week's allocation.
    # Compare source/execution calendar keys, including when a fold starts midweek.
    if config["reset_frequency"] == "weekly":
        keys = lambda index: index.strftime("%G-%V")
    elif config["reset_frequency"] == "monthly":
        keys = lambda index: index.strftime("%Y-%m")
    else:
        keys = lambda index: index.strftime("%Y-%m-%d")
    same_period = np.asarray(keys(signal_index) == keys(prepared.index))
    signals = np.ascontiguousarray((values == 1) & same_period[:, None])
    resets = np.ascontiguousarray(resets)
    return signals, resets


def _partial_exit_inputs(prepared, feature_frames):
    rules = _partial_exit_rules(_partial_exit_config(prepared.settings))
    count, bars, markets = len(rules), len(prepared.index), len(prepared.markets)
    signals = np.empty((count, bars if count else 0, markets if count else 0), dtype=np.bool_)
    resets = np.empty((count, bars if count else 0), dtype=np.bool_)
    fractions = np.empty(count, dtype=np.float64)
    sides = np.empty(count, dtype=np.int8)
    lock_sides = np.empty(count, dtype=np.int8)
    for i, (rule, scope) in enumerate(rules):
        signals[i], resets[i] = _partial_exit_signal_inputs(prepared, feature_frames, rule)
        fractions[i] = rule["fraction"]
        sides[i] = {"long": 1, "short": -1, "both": 0}[rule["side"]]
        lock_sides[i] = scope
    for array in (signals, resets, fractions, sides, lock_sides):
        array.setflags(write=False)
    return signals, resets, fractions, sides, lock_sides


@dataclass(frozen=True)
class _PreparedFutures:
    price_frame: pd.DataFrame
    settings: dict
    index: pd.DatetimeIndex
    markets: list[str]
    numeric: np.ndarray
    contracts: dict
    provenance: str
    contract_hash: str
    settlement_events: int
    initial: float
    fee: float
    slippage: float
    tolerance: float
    model: str
    negative: str
    max_records: int
    max_holding_bars: int
    inputs: tuple
    lifecycle_assumptions: dict
    requested_markets: list[str]
    usage_mask: pd.DataFrame | None
    data_policy_audit: dict
    margin_mode: str = "isolated"
    execution_prices: np.ndarray | None = None
    execution_price_source: str = "opening_price"


def _prepare_numba_futures(
    price_frame: pd.DataFrame, target_weight_frame: pd.DataFrame, spec: VectorBTSpec,
    *, source_cache_dir: Path, timeframe: str, settings: dict[str, Any],
) -> _PreparedFutures:
    allowed = {
        "margin_mode", "leverage", "contracts", "contract_specs_json", "liquidation_model",
        "negative_margin_policy", "funding_interval_hours", "funding_schedule",
        "rebalance_tolerance", "max_records", "auto_add_margin", "save_events",
        "max_holding_hours", "partial_exit", "position_exposure_cap",
        "unverified_lifecycle_policy",
        "funding_missing_policy", "funding_transition_policy", "conflicting_price_policy",
        "funding_start_policy", "missing_price_policy",
        "delisting_policy", "data_policy_preset", "execution_price_source",
    }
    if not isinstance(settings, dict):
        raise ValueError("numba_futures settings must be an object")
    if set(settings) - allowed:
        raise ValueError(f"Unknown numba_futures settings: {sorted(set(settings) - allowed)}")
    partial_config = _partial_exit_config(settings)
    _position_exposure_cap_config(settings)
    policies = numba_data_policies(settings)
    # Resolve once locally; the caller's config remains unchanged. Metadata and
    # direct setting consumers must describe the same policies as preprocessing.
    settings = {**settings, **policies}
    lifecycle_policy = policies["unverified_lifecycle_policy"]
    margin_mode = settings.get("margin_mode", "isolated")
    if margin_mode not in {"isolated", "cross"} or settings.get("auto_add_margin", False) is not False:
        raise ValueError("Numba futures supports margin_mode=isolated or cross (whole account) with auto_add_margin=false only")
    model = settings.get("liquidation_model")
    if model not in {"mark_open", "mark_ohlc"}:
        raise ValueError("Explicit liquidation_model=mark_open or mark_ohlc is required")
    if margin_mode == "cross" and model != "mark_open":
        # Per-market mark highs/lows carry no joint intrabar path across positions.
        raise ValueError("margin_mode=cross supports liquidation_model=mark_open only")
    negative = settings.get("negative_margin_policy", "insurance_cover")
    if negative not in {"error", "insurance_cover"}:
        raise ValueError("negative_margin_policy must be error or insurance_cover")
    if spec.price_column != "opening_price":
        raise ValueError("Numba futures requires opening_price; lag signals before calling the engine")
    if not spec.cash_sharing or spec.group_by is not True or spec.size_type != "targetpercent" or spec.call_seq != "auto":
        raise ValueError("Numba futures requires shared grouped cash, targetpercent and auto order sequence")
    initial = _finite(spec.init_cash, "init_cash", strict=True)
    fee = _finite(spec.fees, "fees")
    slippage = _finite(spec.slippage, "slippage")
    tolerance = _finite(settings.get("rebalance_tolerance", .01), "rebalance_tolerance")
    if fee >= 1 or slippage >= 1:
        raise ValueError("fees and slippage must be below 1")
    max_records = settings.get("max_records", 1_000_000)
    if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records < 1:
        raise ValueError("max_records must be a positive integer")
    if not isinstance(settings.get("save_events", True), bool):
        raise ValueError("save_events must be boolean")
    if timeframe == "daily":
        delta = pd.Timedelta(days=1)
    elif re.fullmatch(r"[1-9][0-9]*m", str(timeframe)):
        delta = pd.Timedelta(minutes=int(timeframe[:-1]))
    else:
        raise ValueError("Futures timeframe must be daily or minutes such as 5m or 60m")
    if pd.Timedelta(days=1) % delta:
        raise ValueError("Futures timeframe must divide one UTC day")
    for rule, _ in _partial_exit_rules(partial_config):
        _partial_exit_delay(rule, delta)
    max_holding_bars = 0
    holding_hours = settings.get("max_holding_hours")
    if holding_hours is not None:
        _finite(holding_hours, "max_holding_hours", strict=True)
        # Decimal avoids rounding e.g. an exact 0.1h / 1m boundary up a bar.
        duration = Decimal(str(holding_hours)) * Decimal(3600)
        max_holding_bars = int((duration / Decimal(int(delta.total_seconds()))).to_integral_value(rounding=ROUND_CEILING))
        if max_holding_bars >= np.iinfo(np.int64).max:
            raise ValueError("max_holding_hours exceeds the supported bar count")
    if price_frame.empty or target_weight_frame.empty or len(price_frame) < 2:
        raise ValueError("Numba futures requires at least two execution rows")
    if not target_weight_frame.index.equals(price_frame.index):
        raise ValueError("Target and execution indices must match exactly")
    if price_frame.columns.has_duplicates or target_weight_frame.columns.has_duplicates:
        raise ValueError("Target and execution markets must be unique")
    markets = sorted(target_weight_frame.columns)
    if not markets or any(not isinstance(m, str) or not m.endswith("/USDT:USDT") for m in markets):
        raise ValueError("Numba futures requires USDT linear markets such as BTC/USDT:USDT")
    if not set(markets) <= set(price_frame.columns):
        raise ValueError("Execution prices are missing target markets")
    requested_markets = markets
    markets, excluded = select_numba_execution_markets_v2(source_cache_dir, price_frame.index, markets, settings)
    unverified = cache_unverified_lifecycle_records(source_cache_dir, markets)
    records = cache_instrument_records(source_cache_dir, markets)
    known_ends = {m: record for m, record in records.items()
                  if record.get("lifecycle_verified", True) and record.get("known_end_exclusive_utc")}
    if unverified and lifecycle_policy == "error":
        raise ValueError("unresolved_lifecycle: enable unverified_lifecycle_policy=observed_prices for research")
    index = pd.DatetimeIndex(pd.to_datetime(price_frame.index, utc=True))
    if index.hasnans or index.has_duplicates or not index.equals(pd.date_range(index[0], index[-1], freq=delta)):
        raise ValueError("Execution timestamps must be complete, sorted, regular UTC bars")
    funding_starts = funding_usage_starts_v2(source_cache_dir, {"engine": "numba_futures", "numba_futures": settings})
    if any(m in funding_starts and funding_starts[m] is None for m in markets):
        raise ValueError("No real funding observation is available to start one or more target markets")
    usage = cache_data_usage_mask(source_cache_dir, target_weight_frame.index, markets, data_usage_starts=funding_starts)
    effective_targets = target_weight_frame[markets] if usage is None else target_weight_frame[markets].where(usage, 0.)
    targets = np.ascontiguousarray(effective_targets.to_numpy(dtype=np.float64))
    del effective_targets  # Full-size tables are dropped as soon as they are used: with 650 markets each is 0.3GB.
    if np.isinf(targets).any():
        raise ValueError("Targets must be finite or NaN (hold)")
    numeric, brackets, contracts, provenance, contract_hash = _contract_arrays(settings, markets)
    opening_frame = _read_frame(source_cache_dir, "opening_price", markets).reindex(index)
    mark_frame = _read_frame(source_cache_dir, "mark_price", markets).reindex(index)
    if not np.array_equal(opening_frame.to_numpy(), price_frame[markets].to_numpy(dtype=float), equal_nan=True):
        raise ValueError("Execution price_frame differs from source opening_price")
    for market in sorted(set(unverified) | set(known_ends) | set(funding_starts).intersection(markets)):
        if market in unverified:
            record = unverified[market]
            if (record.get("data_usage_basis") != "observed_prices" or not record.get("data_start_inclusive")
                    or not record.get("data_end_exclusive") or usage is None):
                raise ValueError(f"Missing observed price coverage for {market}; refresh the observed cache")
        opening_frame[market] = opening_frame[market].where(usage[market].to_numpy())
        mark_frame[market] = mark_frame[market].where(usage[market].to_numpy())
    opening = np.ascontiguousarray(opening_frame.to_numpy())
    del opening_frame
    marks = np.ascontiguousarray(mark_frame.to_numpy())
    del mark_frame
    available = np.isfinite(opening) & np.isfinite(marks) & (opening > 0) & (marks > 0)
    missing = np.isnan(opening) & np.isnan(marks)
    if not (available | missing).all():
        raise ValueError("Execution and mark prices must both be positive finite values or both absent")
    for market in range(len(markets)):
        valid = np.flatnonzero(available[:, market])
        if valid.size and not available[valid[0]:valid[-1] + 1, market].all():
            raise ValueError(f"Missing prices inside available history: {markets[market]}")
    if ((np.nan_to_num(targets, nan=0) != 0) & ~available).any():
        raise ValueError("Nonzero target before listing or outside available market history")
    del targets
    # Strategy orders may fill at a delayed price (e.g. the h:01 minute open); sizing, liquidations,
    # history exits, funding and valuation keep the bar open and marks.
    execution_source = settings.get("execution_price_source", "opening_price")
    if not isinstance(execution_source, str) or not re.fullmatch(r"[A-Za-z0-9_]+", execution_source):
        raise ValueError("execution_price_source must be a cache frame name such as opening_price_m1")
    execution_prices = None
    if execution_source != "opening_price":
        delayed = _read_frame(source_cache_dir, execution_source, markets).reindex(index).to_numpy(dtype=float)
        bad = available & ~(np.isfinite(delayed) & (delayed > 0))
        if bad.any():
            bar, market = np.argwhere(bad)[0]
            raise ValueError(f"execution_price_source {execution_source} has no positive price for "
                             f"{markets[market]} at {index[bar]}")
        execution_prices = np.ascontiguousarray(np.where(available, delayed, np.nan))
        execution_prices.setflags(write=False)
    highs = marks
    lows = marks
    if model == "mark_ohlc":
        highs = np.ascontiguousarray(_read_frame(source_cache_dir, "mark_high_price", markets).reindex(index).to_numpy())
        lows = np.ascontiguousarray(_read_frame(source_cache_dir, "mark_low_price", markets).reindex(index).to_numpy())
        if not (
            np.isfinite(highs[available]).all() and np.isfinite(lows[available]).all()
            and (lows[available] > 0).all()
            and (highs[available] >= marks[available]).all()
            and (lows[available] <= marks[available]).all()
        ):
            raise ValueError("Incomplete or invalid mark high/low data")
    raw_funding = _read_frame(source_cache_dir, "funding_rate", markets)
    funding = np.zeros_like(opening)
    settlement_events = 0
    observed_end_bars = np.full(len(markets), -1, dtype=np.int64)
    end_reasons = np.full(len(markets), 20, dtype=np.int64)
    lifecycle_assumptions = {}
    data_audit = {"excluded_markets": excluded, "funding_replacements": {}, "funding_observed_only": {}, "funding_calendars": {}}
    if "data_policy_preset" in settings:
        data_audit.update(policy_preset=settings["data_policy_preset"], effective_policies=policies)
    if funding_starts:
        adjustments = cache_funding_start_adjustments(source_cache_dir)
        data_audit["funding_start_adjustments"] = {m: adjustments[m] for m in markets if m in funding_starts}
    for market, name in enumerate(markets):
        valid = np.flatnonzero(available[:, market])
        if name in known_ends and policies["delisting_policy"] == "last_available_open":
            record = known_ends[name]
            known_end = pd.to_datetime(record["known_end_exclusive_utc"], utc=True)
            if pd.isna(known_end):
                raise ValueError(f"Invalid known termination time: {name}")
            # Match the collector's complete-candle boundary, not an arbitrary
            # earlier last observation that could merely precede a data gap.
            terminal = known_end.floor(delta) - delta
            if index[0] <= terminal <= index[-1]:
                position = index.get_indexer([terminal])[0]
                if position < 0 or not available[position, market]:
                    raise ValueError(f"Missing final pre-delisting execution or mark price: {name} at {terminal}")
                observed_end_bars[market] = position
                end_reasons[market] = 21
                data_audit.setdefault("delisting_settlements", {})[name] = {
                    "policy": "last_available_open", "lifecycle_verified": True,
                    "known_end_exclusive_utc": known_end.isoformat(),
                    "exit_boundary_utc": terminal.isoformat(), "price_source": "opening_price",
                    "exit_assumption": "last complete trade candle open before known termination; not official settlement price",
                }
        if name in unverified:
            record = unverified[name]
            if valid.size:
                observed_end_bars[market] = valid[-1]
            lifecycle_assumptions[name] = {
                "lifecycle_verified": False, "basis": "observed_prices",
                "data_start_inclusive": record["data_start_inclusive"],
                "data_end_exclusive": record["data_end_exclusive"],
                "exit_boundary_utc": index[valid[-1]].isoformat() if valid.size else None,
                "exit_assumption": "last_available_trade_open; not official delisting settlement",
            }
        if not valid.size:
            continue
        begin, end = index[valid[0]], index[valid[-1]] + pd.Timedelta(nanoseconds=1)
        contract = contracts[name]
        if (policies["funding_missing_policy"] != "error" or policies["funding_transition_policy"] != "error"
                or policies["funding_start_policy"] != "error"):
            record = records.get(name, {})
            explicit_calendar = any(key in owner for owner in (contract, settings)
                                    for key in ("funding_schedule", "funding_interval_hours"))
            hours = contract.get("funding_interval_hours", settings.get("funding_interval_hours", 8))
            schedule = contract.get("funding_schedule", settings.get("funding_schedule"))
            cached_calendar = not explicit_calendar and any(key in record for key in ("funding_schedule", "funding_interval_hours"))
            if cached_calendar:
                hours, schedule = record.get("funding_interval_hours", 8), record.get("funding_schedule")
            data_audit["funding_calendars"][name] = {
                "source": "explicit_settings" if explicit_calendar else "observed_cache" if cached_calendar else "default_8h",
                "interval_hours": hours, "schedule": schedule,
            }
            history = raw_funding[name]
            floor = record.get("data_start_inclusive") or record.get("active_bar_start_inclusive")
            if floor is not None:
                floor = pd.Timestamp(floor)
                floor = floor.tz_localize("UTC") if floor.tzinfo is None else floor.tz_convert("UTC")
                history = history.loc[history.index >= floor]
            uncertainties = [*record.get("funding_transition_uncertainties", []),
                             *observed_funding_uncertainties_v2(source_cache_dir, name)]
            try:
                rates, audit = prepare_funding_observations(history, begin, end,
                    interval_hours=hours, schedule=schedule,
                    transition_uncertainties=uncertainties, missing_policy=policies["funding_missing_policy"],
                    transition_policy=policies["funding_transition_policy"])
            except ValueError as error:
                raise ValueError(f"{name}: {error}") from error
            if audit["replacements"]:
                data_audit["funding_replacements"][name] = audit["replacements"]
            if audit["observed_only_intervals"]:
                data_audit["funding_observed_only"][name] = audit["observed_only_intervals"]
        else:
            expected = funding_settlement_index(
                begin, end, contract.get("funding_interval_hours", settings.get("funding_interval_hours", 8)),
                contract.get("funding_schedule", settings.get("funding_schedule")),
            )
            rates = raw_funding[name].loc[begin:end].dropna()
            if not np.isfinite(rates.to_numpy()).all() or not rates.index.equals(expected):
                raise ValueError(f"Missing or unexpected scheduled funding observations: {name}")
        positions = index.get_indexer(rates.index)
        if (positions < 0).any():
            raise ValueError("Funding settlements must align with execution bars; use a finer timeframe")
        funding[positions, market] = rates.to_numpy()
        settlement_events += len(rates)
    del raw_funding
    inputs = (
        opening, marks, highs, lows, np.ascontiguousarray(available), funding,
        numeric[:, 0].copy(), numeric[:, 1].copy(), numeric[:, 2].copy(), numeric[:, 3].copy(),
        numeric[:, 4].copy(), brackets, numeric[:, 5].copy(), initial, fee, slippage,
        tolerance, model == "mark_ohlc", negative == "insurance_cover", max_records, observed_end_bars, end_reasons,
        max_holding_bars,
    )
    for value in inputs:
        if isinstance(value, np.ndarray):
            value.setflags(write=False)
    return _PreparedFutures(price_frame[markets], json.loads(json.dumps(settings)), index,
        markets, numeric, contracts, provenance, contract_hash, settlement_events, initial,
        fee, slippage, tolerance, model, negative, max_records, max_holding_bars, inputs, lifecycle_assumptions,
        requested_markets, usage, data_audit, margin_mode, execution_prices, execution_source)


def _run_prepared(prepared: _PreparedFutures, target_weight_frame: pd.DataFrame,
                  feature_frames=None, partial_exit_inputs=None, exposure_cap_inputs=None) -> BacktestResultV2:
    price_frame, index, markets = prepared.price_frame, prepared.index, prepared.markets
    numeric, contracts = prepared.numeric, prepared.contracts
    provenance, contract_hash = prepared.provenance, prepared.contract_hash
    settings, initial, model, negative = prepared.settings, prepared.initial, prepared.model, prepared.negative
    settlement_events = prepared.settlement_events
    if (not target_weight_frame.index.equals(price_frame.index) or target_weight_frame.columns.has_duplicates
            or set(target_weight_frame.columns) != set(prepared.requested_markets)):
        raise ValueError("Batch candidates must share exactly the prepared execution index and markets")
    effective_targets = target_weight_frame[markets]  # A new frame, so the caller's stays as it is
    if prepared.usage_mask is not None:
        effective_targets = effective_targets.where(prepared.usage_mask, 0.)
    for market in prepared.lifecycle_assumptions:
        effective_targets.loc[~prepared.inputs[4][:, markets.index(market)], market] = 0.
    targets = np.ascontiguousarray(effective_targets.to_numpy(dtype=np.float64))
    del effective_targets
    if np.isinf(targets).any():
        raise ValueError("Targets must be finite or NaN (hold)")
    if ((np.nan_to_num(targets, nan=0) != 0) & ~prepared.inputs[4]).any():
        raise ValueError("Nonzero target outside available market history")
    if partial_exit_inputs is None:
        partial_exit_inputs = _partial_exit_inputs(prepared, feature_frames)
    if exposure_cap_inputs is None:
        exposure_cap_inputs = _position_exposure_cap_inputs(prepared)
    cross = prepared.margin_mode == "cross"
    cross_markets = np.full(len(markets), cross, dtype=np.bool_)
    account_values, raw_events, book, pending, bankrupt = _simulate(
        *prepared.inputs[:4], targets, *prepared.inputs[4:], *partial_exit_inputs, *exposure_cap_inputs,
        cross_markets, prepared.execution_prices,
    )
    if bankrupt >= 0:
        raise FuturesBankruptcyError(index[bankrupt], account_values[bankrupt, 0])
    account = pd.DataFrame(account_values, index=price_frame.index, columns=ACCOUNT_COLUMNS)
    equity = account["equity"].rename("portfolio_value")
    events = pd.DataFrame(raw_events, columns=EVENT_COLUMNS)
    events["date_utc"] = index.take(events["bar"].astype(int)) if len(events) else pd.Series(dtype="datetime64[ns, UTC]")
    events["pair"] = events["market"].map(dict(enumerate(markets)))
    trades = _trade_table(events, numeric[:, 4], markets)
    fills = events.loc[events["kind"].eq(1)].copy()
    orders = fills[["date_utc", "pair", "trade_id", "amount", "price", "fee"]].copy()
    orders["side"] = np.where(orders["amount"] > 0, "buy", "sell")
    orders["amount"] = orders["amount"].abs()
    orders["trade_id"] = orders["trade_id"].astype(int)
    orders["order_id"] = np.arange(1, len(orders) + 1)
    orders["reason"] = fills["reason"].map(REASONS)
    orders["phase"] = fills["phase"].map({0: "open", 1: "intrabar", 2: "final", 3: "post_reduction"})
    orders = orders.reset_index(drop=True)
    if not math.isclose(initial + trades["profit_abs"].sum(), equity.iloc[-1], rel_tol=1e-9, abs_tol=1e-6):
        raise RuntimeError("Final closed-trade PnL does not reconcile with account equity")
    profits = trades["profit_abs"]
    positive = float(profits.clip(lower=0).sum())
    negative_profits = float(-profits.clip(upper=0).sum())
    summary = pd.Series({
        "Start": equity.index[0], "End": equity.index[-1],
        "Start Value": initial, "End Value": float(equity.iloc[-1]),
        "Total Return [%]": (equity.iloc[-1] / initial - 1) * 100,
        "Max Drawdown [%]": float((1 - equity / equity.cummax()).max() * 100),
        "Total Trades": len(trades), "Total Orders": len(orders),
        "Total Fees Paid": float(book[2]), "Funding PnL": float(book[3]),
        "Liquidation Fees Paid": float(book[4]), "Insurance Credits": float(book[5]),
        "Win Rate [%]": float(profits.gt(0).mean() * 100) if len(profits) else np.nan,
        "Profit Factor": positive / negative_profits if negative_profits else np.nan,
        "Execution Engine": "numba_futures", "Numba Version": version("numba"),
        "Futures Execution Model": "market_open_fixed_quantity",
        "Margin Mode": prepared.margin_mode, "Exchange Leverage": json.dumps(dict(zip(markets, numeric[:, 4].tolist()))),
        "Liquidation Model": model, "Negative Margin Policy": negative,
        "Contract Specs SHA256": contract_hash, "Funding Settlement Events": settlement_events,
        "Unverified Lifecycle Policy": settings.get("unverified_lifecycle_policy", "error"),
        "Unverified Lifecycle Markets": len(prepared.lifecycle_assumptions),
        "Delisting Policy": settings.get("delisting_policy", "error"),
        "Data Policy Preset": settings.get("data_policy_preset", "strict"),
        "Rejected Signals": int(events["kind"].eq(3).sum()),
        "Rejected Attempts": int(book[7]),
        "Unfilled Target Requests": int(book[8] + pending.sum()),
        "Equity Timing": "pre-order mark after opening liquidations; final bar force-closed at trade open",
    })
    metadata = {
        "engine": "numba_futures", "schema_version": 1, "markets": markets,
        "execution": {"init_cash": initial, "fees": prepared.fee, "slippage": prepared.slippage,
                      "price_column": "opening_price", "bar_seconds": (index[1] - index[0]).total_seconds(),
                      **({"strategy_fill_price": prepared.execution_price_source}
                         if prepared.execution_prices is not None else {})},
        "software": {"numba": version("numba"), "numpy": np.__version__, "pandas": pd.__version__},
        "equity_timing": summary["Equity Timing"],
        "contract_specs": contracts, "contract_specs_source": provenance,
        "contract_specs_sha256": contract_hash, "settings": settings,
        "unverified_lifecycle_assumptions": prepared.lifecycle_assumptions,
        "data_policy_audit": prepared.data_policy_audit,
        "liquidation_model": model, "negative_margin_policy": negative,
        "insurance_cover_scope": "bankrupt_full_closes_only",
        "partial_exit_deficit_policy": "remaining_own_collateral_then_maintenance_check",
        "out_of_bracket_open_risk_policy": "liquidate_if_proven_else_error",
        "funding_model": "mark_open_receipts_then_payments_available_then_isolated",
        "order_priority": "all_reductions_then_increases_sorted_by_symbol",
        "profit_ratio_basis": "maximum_isolated_position_margin_observed_at_fills",
        "limitations": [
            "Static supplied contract snapshots, not historical contract rule reconstruction.",
            "Full-position liquidation, not exchange partial liquidation/ADL/order-book replay.",
            "Mark-open model misses intrabar liquidations." if model == "mark_open"
            else "Intrabar liquidation fills at a modeled mark boundary, not historical trade fills.",
            "Insurance cover immediately floors a bankrupt full close's returned balance at zero; this research assumption also covers ordinary/final closes, without reproducing exchange clearance conditions or ADL.",
            "Partial-close losses consume remaining own collateral; maintenance is rechecked at the current mark before any increases.",
        ],
    }
    if cross:
        metadata.update({
            "margin_mode": "cross",
            "cross_liquidation_model": "account_margin_balance_le_total_cross_maintenance_at_mark_open_then_close_all_cross_positions",
            "cross_available_balance": "max(0, wallet + sum_cross_upnl_at_mark - sum_cross_mark_notional_over_leverage)",
            "insurance_cover_scope": "negative_cross_wallet_after_all_cross_positions_closed",
            "insurance_attribution": "pro_rata_net_loss_of_full_closes_since_last_checkpoint_else_notional",
            "partial_exit_deficit_policy": "shared_cross_wallet_then_account_maintenance_check",
            "out_of_bracket_open_risk_policy": "liquidate_if_last_bracket_lower_bound_proves_else_error",
            "funding_model": "mark_open_receipts_then_payments_from_shared_cross_wallet",
            "profit_ratio_basis": "maximum_entry_price_initial_margin_observed_at_fills",
        })
        metadata["limitations"] = [
            *metadata["limitations"][:3],
            "Cross liquidation closes every cross position at once; Binance smart/partial liquidation order, IOC fills and ADL are not modeled.",
            "Cross liquidation is checked only at the opening mark (after funding and after reductions); intrabar cross liquidations are missed.",
            "Available balance follows Binance's generic formula and counts unrealized profit; insurance cover floors a flat negative wallet at zero.",
            "isolated_collateral is always 0 and free_cash is the shared cross wallet, which may be negative while positions remain.",
        ]
    if prepared.max_holding_bars > 0:
        summary.loc["Max Holding Hours"] = settings["max_holding_hours"]
        summary.loc["Max Holding Bars"] = prepared.max_holding_bars
        summary.loc["Time Exits"] = int((events["kind"].eq(1) & events["reason"].eq(22)).sum())
        metadata["time_exit"] = {
            "max_holding_hours": settings["max_holding_hours"],
            "max_holding_bars": prepared.max_holding_bars,
            "clock": "first_fill_until_full_close; partial_adjustments_do_not_reset",
            "execution": "first_open_at_or_after_deadline; pre_order_equity_snapshot",
            "priority": "funding_then_open_liquidation_then_history_end_then_time_exit_then_targets",
            "reentry": "explicit_zero_target_then_later_nonzero; no_same_bar_reentry",
        }
    if settings.get("partial_exit") is not None:
        partial_config = _partial_exit_config(settings)
        per_side = "signal_feature" not in partial_config
        partial_fills = events["kind"].eq(1) & events["reason"].eq(24)
        summary.loc["Partial Exits"] = int(partial_fills.sum())
        summary.loc["Long Partial Exits"] = int((partial_fills & events["amount"].lt(0)).sum())
        summary.loc["Short Partial Exits"] = int((partial_fills & events["amount"].gt(0)).sum())
        metadata["partial_exit"] = {
            **partial_config,
            "quantity_basis": "actual_position_lots_at_execution_open; round_down_to_amount_step",
            "state_scope": "per_market_and_side" if per_side else "per_market",
            "attempts": "one_per_rule_per_market_per_UTC_reset_period; rejected_attempts_are_not_retried",
            "signal_sha256": hashlib.sha256(memoryview(partial_exit_inputs[0])).hexdigest(),
            "priority": "funding_open_liquidation_history_end_time_exit_final_exit_then_partial_exit_then_targets",
            "target_policy": (
                "cancel_old_pending; allow_same_side_nonincreasing_lots_and_zero_exits; "
                "block_increases_direct_reversals_and_same_side_reentry_until_that_rules_calendar_reset; "
                "after_full_close_other_side_uses_its_own_lock_on_a_later_new_target"
                if per_side else
                "cancel_old_pending; allow_same_side_nonincreasing_lots_and_zero_exits; "
                "block_increases_reversals_reentry_until_calendar_reset"
            ),
            "period_boundary": "ignore_lagged_signals_from_previous_reset_period",
        }
    exposure_config = _position_exposure_cap_config(settings)
    if exposure_config is not None:
        cap_fills = events["kind"].eq(1) & events["reason"].eq(26)
        summary.loc["Position Exposure Cap Exits"] = int(cap_fills.sum())
        summary.loc["Long Position Exposure Cap Exits"] = int((cap_fills & events["amount"].lt(0)).sum())
        summary.loc["Short Position Exposure Cap Exits"] = int((cap_fills & events["amount"].gt(0)).sum())
        metadata["position_exposure_cap"] = {
            **exposure_config,
            "basis": "abs(actual_quantity)*opening_mark/common_pre_order_account_equity",
            "trigger_tolerance": 1e-12,
            "execution": "same_open_trade_price_with_existing_slippage_tick_fees_and_"
                         + ("shared_cross_wallet_rules" if cross else "isolated_collateral_rules"),
            "priority": "funding_open_liquidation_history_end_time_exit_final_exit_partial_exit_then_cap_then_targets",
            "quantity": "floor(reduce_to*pre_order_equity/opening_mark/amount_step); reduce_only",
            "target_policy": "cancel_pending_on_breach; allow_zero_and_same_side_nonincreasing_lots; block_increase_direct_reversal_and_same_side_reentry_until_UTC_reset",
            "minimum_order": "record_rejection_retry_on_later_bars; full_close_exempt_from_order_minima",
            "cash": "released_collateral_plus_realized_pnl_minus_fees_to_shared_cash; no_new_allocation_generated",
            "limitations": "opening_observations_only; not_a_continuous_intrabar_or_post_fee_hard_cap; new_entries_checked_on_next_bar",
        }
    events["kind"] = events["kind"].map({1: "fill", 2: "funding", 3: "rejected", 4: "cancelled"})
    events["reason"] = events["reason"].map(REASONS).fillna("funding")
    events["phase"] = events["phase"].map({0: "open", 1: "intrabar", 2: "final", 3: "post_reduction"})
    # A batch consumer may edit one result without changing later candidates' metadata/settings.
    metadata = json.loads(json.dumps(metadata, allow_nan=False))
    result = BacktestResultV2(
        equity, summary, trades, orders, account,
        pd.DataFrame(prepared.inputs[0].copy(), index=price_frame.index, columns=markets), initial,
        metadata=metadata, events=events if settings.get("save_events", True) else None,
    )
    record_data_policy_audit_v2(result)
    return result


def _preparation_cache_key(price_frame, target_weight_frame, spec, source_cache_dir, timeframe, settings):
    """Describe preparation inputs; price values are compared against the saved copy."""
    if not isinstance(settings, dict):
        return None
    try:
        source = Path(source_cache_dir).resolve()
        names = ["opening_price", "mark_price", "funding_rate"]
        if numba_data_policies(settings)["missing_price_policy"] == "exclude_market":
            names.append("trade_price")
        for optional in ("instruments", "manifest"):
            path = source / (optional + ".json")
            if path.is_file():
                # Validity/coverage changes must invalidate shared preparation too.
                names.append(optional + ".json")
        if settings.get("liquidation_model") == "mark_ohlc":
            names.extend(["mark_high_price", "mark_low_price"])
        execution_source = settings.get("execution_price_source", "opening_price")
        if isinstance(execution_source, str) and execution_source not in names:
            names.append(execution_source)
        files = []
        for name in names:
            stat = (source / (name if name.endswith(".json") else name + ".parquet")).stat()
            files.append((name, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        contract_digest = None
        if "contract_specs_json" in settings:
            contract_digest = hashlib.sha256(Path(settings["contract_specs_json"]).read_bytes()).hexdigest()
        return (
            str(source), timeframe, json.dumps(asdict(spec), sort_keys=True),
            json.dumps(settings, sort_keys=True), tuple(files), contract_digest,
            tuple(price_frame.columns), type(price_frame.columns), str(price_frame.columns.dtype),
            tuple(price_frame.columns.names),
            type(price_frame.index), str(price_frame.index.dtype), tuple(price_frame.index.names),
            getattr(price_frame.index, "freqstr", None), tuple(sorted(target_weight_frame.columns)),
        )
    except (OSError, TypeError, ValueError):
        # Let the ordinary preparation path report invalid inputs or missing files.
        return None


def run_numba_futures_backtest_v2(
    price_frame: pd.DataFrame, target_weight_frame: pd.DataFrame, spec: VectorBTSpec,
    *, source_cache_dir: Path, timeframe: str, settings: dict[str, Any],
    prepared_cache: dict[str, Any] | None = None,
    feature_frames: dict[str, pd.DataFrame] | None = None,
) -> BacktestResultV2:
    """Run a complete independent account; calls share no mutable simulation state."""
    key = None
    if prepared_cache is not None:
        key = _preparation_cache_key(price_frame, target_weight_frame, spec, source_cache_dir, timeframe, settings)
        cached = prepared_cache.get("numba_futures")
        if key is not None and cached is not None and cached[0] == key:
            prepared = cached[1]
            if prepared.price_frame.equals(price_frame[prepared.markets]):
                return _run_prepared(prepared, target_weight_frame, feature_frames)
        # Retain at most one set and release it before allocating replacement arrays.
        prepared_cache.pop("numba_futures", None)
        cached = None
        prepared = None
    prepared = _prepare_numba_futures(price_frame, target_weight_frame, spec,
        source_cache_dir=source_cache_dir, timeframe=timeframe, settings=settings)
    if prepared_cache is not None and key is not None:
        prepared_cache["numba_futures"] = (key, prepared)
    return _run_prepared(prepared, target_weight_frame, feature_frames)


def iter_numba_futures_backtests_v2(
    price_frame: pd.DataFrame, target_weight_frames, spec: VectorBTSpec,
    *, source_cache_dir: Path, timeframe: str, settings: dict[str, Any],
    workers: int = 1, memory_budget_mb: float = 1024,
    feature_frames: dict[str, pd.DataFrame] | None = None,
):
    """Bounded independent-candidate evaluation; yield in input order.

    Prices/rules/funding are validated once and shared read-only. Each candidate
    has its own cash, collateral and records. The consumer must release results
    rather than collecting an unbounded list. This is not within-account parallelism.
    """
    if type(workers) is not int or not 1 <= workers <= 32:
        raise ValueError("workers must be an integer in [1, 32]")
    budget = _finite(memory_budget_mb, "memory_budget_mb", strict=True) * 1024 ** 2
    candidates = iter(target_weight_frames)
    first = next(candidates, None)
    if first is None:
        return
    first = first.copy(deep=True)
    prepared = _prepare_numba_futures(price_frame, first, spec, source_cache_dir=source_cache_dir,
                                     timeframe=timeframe, settings=settings)
    partial_exit_inputs = _partial_exit_inputs(prepared, feature_frames)
    exposure_cap_inputs = _position_exposure_cap_inputs(prepared)
    # Conservative array + dataframe allowance; not a process-RSS hard limit.
    shared = sum(value.nbytes for value in prepared.inputs if isinstance(value, np.ndarray))
    shared += sum(value.nbytes for value in partial_exit_inputs if isinstance(value, np.ndarray))
    shared += sum(value.nbytes for value in exposure_cap_inputs)
    bars, markets = price_frame.shape
    # At most one funding, two opening-liquidation/cancel, two target, two order
    # and two intrabar-liquidation/cancel events per bar/market. A timed close
    # can also cancel a pending request and block its same-bar replacement.
    # Twelve bounds these combinations without allocating a timer history table.
    # Include the initial allocation and growth/formatting allowance. Small jobs
    # cannot produce max_records events, so need not reserve that entire ceiling.
    partial_rules = len(partial_exit_inputs[2])
    event_bound = 16 if partial_rules else 12 if prepared.max_holding_bars > 0 else 10
    exposure_enabled = bool(len(exposure_cap_inputs[0]))
    if exposure_enabled:
        event_bound += 4
    record_bound = min(prepared.max_records, max(256, event_bound * bars * len(prepared.markets)))
    per_worker = bars * (10 * 8 * 3 + markets * 8 * 4) + record_bound * 18 * 8 * 8
    if prepared.max_holding_bars > 0:
        per_worker += len(prepared.markets) * 9
    per_worker += partial_rules * len(prepared.markets)
    if partial_rules:
        per_worker += len(prepared.markets)  # Same-open full-close direction, int8.
    if exposure_enabled:
        per_worker += len(prepared.markets) * 10  # Lock, attempt bar, rejection reason.
    if shared + workers * per_worker > budget:
        raise ValueError("Batch estimate exceeds memory_budget_mb; reduce workers/max_records or increase the explicit budget")
    if workers == 1:
        yield _run_prepared(prepared, first, partial_exit_inputs=partial_exit_inputs, exposure_cap_inputs=exposure_cap_inputs)
        for target in candidates:
            yield _run_prepared(prepared, target.copy(deep=True), partial_exit_inputs=partial_exit_inputs, exposure_cap_inputs=exposure_cap_inputs)
        return
    from itertools import chain
    pending = deque()
    with ThreadPoolExecutor(max_workers=workers) as executor:
        try:
            for target in chain([first], candidates):
                # Copy on the producer thread, before advancing a possibly reused
                # generator buffer; copying inside the worker is too late.
                snapshot = target.copy(deep=True)
                pending.append(executor.submit(_run_prepared, prepared, snapshot, None, partial_exit_inputs, exposure_cap_inputs))
                if len(pending) == workers:
                    yield pending.popleft().result()
            while pending:
                yield pending.popleft().result()
        finally:
            for future in pending:
                future.cancel()
