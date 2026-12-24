"""Explicit UTC settlement calendars shared by futures collection and execution."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pandas as pd


BINANCE_ARCHIVE_CALENDAR_VERSION = 2
BINANCE_HOURLY_REVERSION_SOURCE = "https://www.binance.com/en/support/announcement/detail/e4445d0389ce4defa6009021fcf6ee46"


def _utc(value: Any) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    if pd.isna(stamp):
        raise ValueError("Funding schedule timestamps must be valid UTC dates")
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _interval(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("Funding interval_hours must be positive and divide one UTC day")
    hours = float(value)
    if not math.isfinite(hours) or hours <= 0 or 24 % hours:
        raise ValueError("Funding interval_hours must be positive and divide one UTC day")
    return hours


def normalize_funding_schedule(schedule: Any) -> list[dict[str, Any]] | None:
    """Each start is inclusive; the next start ends that segment, exclusively."""
    if schedule is None:
        return None
    if not isinstance(schedule, list) or not schedule:
        raise ValueError("funding_schedule must be a non-empty list of start/interval_hours segments")
    result = []
    previous = None
    for segment in schedule:
        if not isinstance(segment, dict) or set(segment) != {"start", "interval_hours"}:
            raise ValueError("Each funding_schedule segment requires only start and interval_hours")
        if not isinstance(segment["start"], str):
            raise ValueError("Funding schedule start must be a UTC date string")
        start = _utc(segment["start"])
        hours = _interval(segment["interval_hours"])
        # start is an effective boundary, not necessarily a settlement. For
        # example, hourly funding can stop after 04:00, with a four-hour calendar
        # effective from 05:00 and the next settlement at 08:00 UTC.
        if start != start.floor("h"):
            raise ValueError("Funding schedule start must align to a UTC hour")
        if previous is not None and start <= previous:
            raise ValueError("Funding schedule starts must be unique and strictly increasing")
        result.append({"start": start.isoformat(), "interval_hours": hours})
        previous = start
    return result


def resolve_binance_archive_funding_calendar(row_schedule, funding: pd.Series):
    """Resolve only rule-proven transitions; describe ambiguous gaps separately.

    row_schedule records the first CSV row carrying each interval label. Labels
    alone cannot establish the effective boundary of an interval increase.
    Missing rows never supply evidence that a funding event did not occur.
    """
    rows = normalize_funding_schedule(row_schedule)
    if rows is None:
        raise ValueError("Archive funding interval labels are required")
    dates = pd.DatetimeIndex(pd.to_datetime(funding.index, utc=True))
    values = pd.to_numeric(funding, errors="raise").to_numpy(dtype=float)
    if dates.has_duplicates or not dates.is_monotonic_increasing or not dates.equals(dates.floor("h")):
        raise ValueError("Archive funding evidence must have unique sorted UTC-hour timestamps")
    series = pd.Series(values, index=dates)
    schedule, evidence, uncertainties = [dict(rows[0])], [], []
    policy_start = pd.Timestamp("2026-01-02T12:00:00Z")
    hour = pd.Timedelta(hours=1)
    for i, segment in enumerate(rows[1:], 1):
        stamp, hours = _utc(segment["start"]), segment["interval_hours"]
        previous = rows[i - 1]
        previous_hours = previous["interval_hours"]
        prior = dates[(dates >= _utc(previous["start"])) & (dates < stamp)]
        adjusted = dict(segment)
        proven = False
        if len(prior) and previous_hours == 1 and hours == 4 and stamp == stamp.floor("4h"):
            last = prior[-1]
            window = pd.date_range(last - 15 * hour, last, freq=hour)
            rates = series.reindex(window)
            full_run = (window[0] >= _utc(previous["start"]) and rates.notna().all()
                        and rates.map(lambda x: math.isfinite(x) and abs(x) <= 0.00025).all())
            # A reset witness prevents applying the new 16-cycle rule to a longer
            # streak governed by a different or subsequently changed venue rule.
            # The first archive segment may start partway through a pre-existing
            # hourly regime. Only a recorded preceding interval change proves
            # the beginning of that regime; a cache boundary cannot reset it.
            reset = i > 1 and window[0] == _utc(previous["start"])
            before = window[0] - hour
            if before in series.index and before >= _utc(previous["start"]):
                reset = math.isfinite(series.loc[before]) and abs(series.loc[before]) > 0.00025
            if full_run and last >= policy_start and (reset or last == policy_start):
                effective = last + hour
                # The declared first four-hour row may follow a missing four-hour
                # event. Move the boundary, but retain that genuine missing event.
                if effective <= stamp:
                    adjusted["start"] = effective.isoformat()
                    evidence.append({"rule": "binance_um_hourly_to_four_hour_20260102", "source": BINANCE_HOURLY_REVERSION_SOURCE,
                                     "last_hourly_settlement": last.isoformat(), "qualifying_cycles": 16,
                                     "maximum_absolute_rate": 0.00025, "effective_start": effective.isoformat(),
                                     "first_interval_row": stamp.isoformat()})
                    proven = True
        if len(prior) and hours > previous_hours and not proven:
            beginning = prior[-1] + pd.Timedelta(hours=previous_hours)
            if beginning < stamp:
                uncertainties.append({"start_inclusive": beginning.isoformat(), "end_exclusive": stamp.isoformat(),
                                      "previous_interval_hours": previous_hours, "new_interval_hours": hours,
                                      "reason": "Interval label change does not prove the effective settlement boundary"})
        schedule.append(adjusted)
    return normalize_funding_schedule(schedule), evidence, uncertainties


def funding_settlement_index(
    start: Any,
    end: Any,
    interval_hours: float = 8,
    schedule: Any = None,
) -> pd.DatetimeIndex:
    """Expected events in [start, end), anchored to UTC midnight, never inferred from gaps."""
    start, end = _utc(start), _utc(end)
    if start > end:
        raise ValueError("Funding calendar start must not be after end")
    normalized = normalize_funding_schedule(schedule)
    if normalized is None:
        segments = [{"start": start.normalize().isoformat(), "interval_hours": _interval(interval_hours)}]
    else:
        segments = normalized
        if _utc(segments[0]["start"]) > start:
            raise ValueError("Funding schedule must cover the requested start")
    result = pd.DatetimeIndex([], tz="UTC")
    for i, segment in enumerate(segments):
        lower = max(start, _utc(segment["start"]))
        upper = min(end, _utc(segments[i + 1]["start"])) if i + 1 < len(segments) else end
        if lower >= upper:
            continue
        delta = pd.Timedelta(hours=segment["interval_hours"])
        first = lower.ceil(delta)
        if first < upper:
            result = result.append(pd.date_range(first, upper, freq=delta, inclusive="left"))
    return result


def load_funding_schedule(path: Path) -> list[dict[str, Any]]:
    """Read a segment list, or reuse a v2 grid's freqtrade.funding_schedule."""
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(payload, dict):
        payload = payload.get("backtest_spec_template", {}).get("freqtrade", {}).get("funding_schedule")
    normalized = normalize_funding_schedule(payload)
    if normalized is None:
        raise ValueError("Schedule JSON must contain a segment list or a v2 grid funding_schedule")
    return normalized


def prepare_funding_observations(
    observations: pd.Series, start, end, *, interval_hours=8, schedule=None,
    transition_uncertainties=(), missing_policy="error", transition_policy="error",
):
    """Prepare settlement events without mutating observations or borrowing future rates."""
    if missing_policy not in {"error", "previous_observation"}:
        raise ValueError("funding_missing_policy must be error or previous_observation")
    if transition_policy not in {"error", "observed_only"}:
        raise ValueError("funding_transition_policy must be error or observed_only")
    start, end = _utc(start), _utc(end)
    actual = pd.to_numeric(observations.copy(), errors="raise")
    actual.index = pd.DatetimeIndex(pd.to_datetime(actual.index, utc=True))
    if actual.index.has_duplicates or not actual.index.is_monotonic_increasing or actual.index.hasnans:
        raise ValueError("Funding observations require unique sorted timestamps")
    actual = actual.loc[actual.index < end].dropna()
    if not actual.map(math.isfinite).all():
        raise ValueError("Funding observations must be finite")
    expected = funding_settlement_index(start, end, interval_hours, schedule)
    observed = actual.loc[(actual.index >= start) & (actual.index < end)]
    uncertain_expected = pd.Series(False, index=expected)
    uncertain_observed = pd.Series(False, index=observed.index)
    intervals = []
    bounds = []
    for segment in transition_uncertainties:
        lower, upper = _utc(segment["start_inclusive"]), _utc(segment["end_exclusive"])
        if lower >= upper:
            raise ValueError("Invalid funding transition uncertainty interval")
        lower, upper = max(start, lower), min(end, upper)
        if lower >= upper:
            continue
        bounds.append((lower, upper))
    merged = []
    for lower, upper in sorted(bounds):
        if merged and lower <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(upper, merged[-1][1]))
        else:
            merged.append((lower, upper))
    for lower, upper in merged:
        expected_mask = (expected >= lower) & (expected < upper)
        observed_mask = (observed.index >= lower) & (observed.index < upper)
        if transition_policy == "error":
            if (len(expected[expected_mask].difference(observed.index))
                    or len(observed.index[observed_mask].difference(expected))):
                raise ValueError("unverified_funding_transition: use funding_transition_policy=observed_only for research")
            continue
        uncertain_expected |= expected_mask
        uncertain_observed |= observed_mask
        intervals.append({"start_inclusive": lower.isoformat(), "end_exclusive": upper.isoformat(),
                          "omitted_expected_timestamps_utc": [t.isoformat() for t in expected[expected_mask].difference(observed.index)],
                          "observed_timestamps_utc": [t.isoformat() for t in observed.index[observed_mask]]})
    # In uncertain boundaries keep real events, including those off the provisional calendar.
    expected = expected[~uncertain_expected.to_numpy()].union(observed.index[uncertain_observed.to_numpy()]).sort_values()
    if not observed.index.difference(expected).empty:
        raise ValueError("Missing or unexpected scheduled funding observations: unexpected settlement")
    missing = expected.difference(observed.index)
    if len(missing) and missing_policy == "error":
        raise ValueError("Missing or unexpected scheduled funding observations: missing settlement")
    prepared = observed.reindex(expected)
    replacements = []
    # Source lookups always use actual, never this newly filled series.
    for stamp in missing:
        position = actual.index.searchsorted(stamp, side="left") - 1
        if position < 0:
            raise ValueError(f"No previous observed funding rate for {stamp}; future values cannot be used")
        source = actual.index[position]
        value = float(actual.iloc[position])
        prepared.loc[stamp] = value
        replacements.append({"timestamp_utc": stamp.isoformat(), "rate": value,
                             "source_timestamp_utc": source.isoformat(), "policy": "previous_observation"})
    return prepared, {"replacements": replacements, "observed_only_intervals": intervals}
