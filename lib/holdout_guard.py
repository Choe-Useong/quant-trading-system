"""Stop a performance calculation that would look into a period kept for a final check.

notes/holdout_registry.csv lists the periods. Rows with status "unopened" or "unseen_accumulating" are closed.
Opening one is the user's decision: record it in the registry first, then run. An opened row needs an end date;
the days after it stay closed in a new row. Without a registry file (the public copy) nothing is closed. Rows meant only for one kind of
model ("ml_only_unopened") are not enforced here, because a run does not say what it is for.
"""
from __future__ import annotations

import csv
from pathlib import Path
import re

import pandas as pd

REGISTRY = Path(__file__).resolve().parents[1] / "notes" / "holdout_registry.csv"
CLOSED = {"unopened", "unseen_accumulating"}
# Market names a registry domain covers; None: no backtest in this repository reads that data.
DOMAIN_MARKETS = {
    "binance_alt_perp_1h": re.compile(r"(?!BTC/|ETH/)[^/]+/USDT:USDT"),
    "deribit_btc_eth_options": None,
}


class HoldoutPeriodError(SystemExit):
    """Ends the whole run: a grid records ordinary errors per candidate and would go on."""


def _closed_periods(registry: Path) -> list[tuple[str, pd.Timestamp, pd.Timestamp | None]]:
    if not registry.is_file():
        return []
    with registry.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    if any(row["status"] == "opened" and not row["period_end"] for row in rows):
        raise HoldoutPeriodError("notes/holdout_registry.csv: an opened row needs period_end; put the days after it in a "
                                 "new unseen_accumulating row, or all future data would be open")
    return [(row["domain"], pd.Timestamp(row["period_start"], tz="UTC"),
             pd.Timestamp(row["period_end"], tz="UTC") + pd.Timedelta(days=1) if row["period_end"] else None)
            for row in rows if row["status"] in CLOSED]


def refuse_holdout_rows(index: pd.Index, markets, *, registry: Path | None = None) -> None:
    """index: the bars whose prices are evaluated; markets: the names evaluated on them."""
    names = [str(market) for market in markets]
    times = None
    for domain, start, end in _closed_periods(registry or REGISTRY):
        if domain not in DOMAIN_MARKETS:
            raise HoldoutPeriodError(f"holdout registry domain {domain} has no market rule in lib/holdout_guard.py")
        pattern = DOMAIN_MARKETS[domain]
        hit = next((name for name in names if pattern.fullmatch(name)), None) if pattern is not None else None
        if hit is None:
            continue
        if times is None:
            times = pd.DatetimeIndex(pd.to_datetime(index, utc=True))
        inside = times[(times >= start) & ((times < end) if end is not None else True)]
        if len(inside):
            raise HoldoutPeriodError(
                f"Stopped: {inside.min()} to {inside.max()} of {hit} is inside the closed holdout period of {domain} "
                f"(from {start.date()}). Use data that ends before it, or get the user's permission and record the "
                f"opening in notes/holdout_registry.csv first.")
