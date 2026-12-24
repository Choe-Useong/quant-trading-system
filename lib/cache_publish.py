"""Build a data cache in a staging folder, check it, then replace the one in use.

A failed build or a failed check leaves the cache that live runs read untouched.
"""
from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pandas as pd

from lib.storage import replace_file

PRICE_FRAMES = ("trade_price", "total_return_price", "signal_price")
CHANGED_VALUE_TOLERANCE = 0.001
# A source may take back a holiday or incomplete last row; more than this is a truncated download.
MAX_LAST_DATE_STEP_BACK = pd.Timedelta(days=5)


class CacheCheckError(RuntimeError):
    """The new cache is unusable; the previous one was kept."""


def _wide_frame(path: Path) -> pd.DataFrame | None:
    """A date-indexed numeric frame, or None for tables such as market_meta."""
    frame = pd.read_parquet(path)
    if not isinstance(frame.index, pd.DatetimeIndex) or not all(map(pd.api.types.is_numeric_dtype, frame.dtypes)):
        return None
    return frame


def _errors(name: str, new: pd.DataFrame, old: pd.DataFrame | None) -> list[str]:
    if new.empty:
        return [f"{name}: empty"]
    errors = []
    if not new.index.is_unique or not new.index.is_monotonic_increasing:
        errors.append(f"{name}: dates are repeated or out of order")
        return errors
    values = new.to_numpy(dtype="float64")
    if np.isinf(values).any():
        errors.append(f"{name}: infinite values")
    if old is not None and not old.empty:
        if name in PRICE_FRAMES:
            # Only values that were fine before: some known bad source prices are kept (DATA-021).
            was_bad = old.reindex(index=new.index, columns=new.columns).to_numpy(dtype="float64") <= 0
            broken = new.columns[((values <= 0) & ~was_bad).any(axis=0)]
            if len(broken):
                errors.append(f"{name}: new prices at or below zero in {', '.join(map(str, broken[:5]))}")
        if new.index.max() < old.index.max() - MAX_LAST_DATE_STEP_BACK:
            errors.append(f"{name}: last date went back from {old.index.max().date()} to {new.index.max().date()}")
        lost = old.columns.difference(new.columns)
        if len(lost) * 2 > len(old.columns):
            errors.append(f"{name}: {len(lost)} of {len(old.columns)} markets disappeared")
    return errors


def _difference(name: str, new: pd.DataFrame, old: pd.DataFrame) -> str:
    rows, columns = new.index.intersection(old.index), new.columns.intersection(old.columns)
    a, b = new.loc[rows, columns].to_numpy(dtype="float64"), old.loc[rows, columns].to_numpy(dtype="float64")
    both = np.isfinite(a) & np.isfinite(b)
    changed = both & (np.abs(a - b) > CHANGED_VALUE_TOLERANCE * np.abs(b))
    return (
        f"cache_check={name} rows={len(old)}->{len(new)} last={new.index.max().date()} "
        f"markets_added={len(new.columns.difference(old.columns))} markets_lost={len(old.columns.difference(new.columns))} "
        f"past_changed={int(changed.sum())} past_removed={int((np.isfinite(b) & ~np.isfinite(a)).sum())} "
        f"changed_markets={int(changed.any(axis=0).sum())}"
    )


def check_cache(stage: Path, target: Path) -> list[str]:
    """Report lines comparing stage with target; raises CacheCheckError when stage must not be used."""
    paths = sorted(stage.glob("*.parquet"))
    if not paths:
        raise CacheCheckError(f"No cache files were built for {target}")
    lines, errors = [], []
    for path in paths:
        new = _wide_frame(path)
        if new is None:
            continue
        previous = target / path.name
        old = _wide_frame(previous) if previous.exists() else None
        errors.extend(_errors(path.stem, new, old))
        if old is not None and not old.empty and not new.empty and new.index.is_unique and old.index.is_unique:
            lines.append(_difference(path.stem, new, old))
    if errors:
        raise CacheCheckError(f"Kept the previous cache in {target}: " + "; ".join(errors))
    return lines


@contextmanager
def staged_cache(target: Path) -> Iterator[Path]:
    """Yield an empty folder to build in; on success check it and move its files over target.

    Files in target that were not rebuilt stay. Each file is replaced whole.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{target.name}-", dir=target.parent) as folder:
        stage = Path(folder)
        yield stage
        for line in check_cache(stage, target):
            print(line)
        target.mkdir(parents=True, exist_ok=True)
        for path in sorted(stage.iterdir()):
            replace_file(path, target / path.name)
