#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pandas as pd

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib.cache_publish import staged_cache
from us_stock_live.active_profile import resolve_profile_reference


DEFAULT_PROFILE_JSON = ROOT_DIR / "us_stock_live" / "configs" / "us_2x_ugl_tlt_mom126_top3_p975.json"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Update the stock-live price cache using the existing stock/FX cache builders."
    )
    parser.add_argument("--profile-json", default=str(DEFAULT_PROFILE_JSON), help="Stock-live profile JSON path.")
    parser.add_argument("--start", default="", help="Override download start date.")
    parser.add_argument("--end", default="", help="Override exclusive download end date.")
    parser.add_argument("--period", default="", help="Override yfinance period, for example max.")
    parser.add_argument("--dry-run", action="store_true", help="Print commands without running them.")
    parser.add_argument(
        "--recent-completeness-rows",
        type=int,
        default=10,
        help=(
            "After building signal_price.parquet, drop rows in the latest N rows "
            "when any market is missing. This protects cross-sectional live ranks "
            "from partially populated latest Yahoo rows."
        ),
    )
    return parser


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_path(path: str | Path) -> Path:
    path = Path(path)
    if path.is_absolute():
        return path
    return ROOT_DIR / path


def _run(command: list[str], *, dry_run: bool) -> None:
    print(" ".join(command))
    if dry_run:
        return
    subprocess.run(command, cwd=ROOT_DIR, check=True)


def _coerce_bool(value: Any, *, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"Cannot parse boolean value: {value!r}")


RESERVED_CACHE_NAMES = {"signal_price", "trade_price", "market_warning", "market_meta"}


def _reference_tickers(data: dict[str, Any]) -> dict[str, list[str]]:
    """Profile data.reference_tickers: {"tip_price": ["TIP"]} -> separate <name>.parquet files.

    Reference prices stay out of signal_price.parquet so they never enter the strategy's cross-section ranks.
    """
    raw = data.get("reference_tickers") or {}
    if not isinstance(raw, dict):
        raise ValueError("Profile data.reference_tickers must be an object of {cache_name: [tickers]}")
    result: dict[str, list[str]] = {}
    for name, tickers in raw.items():
        name = str(name).strip()
        if not name.isidentifier() or name in RESERVED_CACHE_NAMES:
            raise ValueError(f"Invalid reference_tickers cache name: {name!r}")
        if isinstance(tickers, str) or not tickers or not all(str(t).strip() for t in tickers):
            raise ValueError(f"reference_tickers.{name} must be a non-empty list of tickers")
        result[name] = [str(t).strip() for t in tickers]
    return result


def _download_command(
    tickers: list[str],
    *,
    trade_csv: Path,
    signal_csv: Path,
    data: dict[str, Any],
    signal_only: bool,
    period: str,
    start: str,
    end: str,
) -> list[str]:
    command = [
        sys.executable,
        "scripts/build_fx_adjusted_stock_universe.py",
        "--tickers",
        ",".join(tickers),
        "--out-csv",
        str(trade_csv),
        "--signal-out-csv",
        str(signal_csv),
        "--interval",
        str(data.get("interval", "1d")),
        "--price-field",
        str(data.get("price_field", "Close")),
        "--fx-series",
        str(data.get("fx_series", "DEXKOUS")),
    ]
    if signal_only:
        command.append("--signal-only")
    if period:
        command.extend(["--period", str(period)])
    else:
        if start:
            command.extend(["--start", str(start)])
        if end:
            command.extend(["--end", str(end)])
    return command


def _align_reference_to_signal(source_cache_dir: Path, name: str, *, dropped_dates: list[pd.Timestamp], dry_run: bool) -> None:
    """Keep reference rows only up to the last signal_price date and drop the dates signal_price dropped."""
    if dry_run:
        print(f"reference_align=dry_run name={name}")
        return
    signal = pd.read_parquet(source_cache_dir / "signal_price.parquet")
    reference_path = source_cache_dir / f"{name}.parquet"
    reference = pd.read_parquet(reference_path).sort_index()
    keep = (reference.index <= signal.index.max()) & ~reference.index.isin(pd.DatetimeIndex(dropped_dates))
    aligned = reference.loc[keep]
    if aligned.empty:
        raise ValueError(f"Refusing to write empty {name}.parquet after aligning to signal_price")
    aligned.to_parquet(reference_path)
    print(
        f"reference_align=updated name={name} dropped={int((~keep).sum())} rows={len(aligned)} "
        f"latest={aligned.index.max().date()}"
    )


def _drop_recent_incomplete_signal_rows(
    source_cache_dir: Path, *, recent_rows: int, dry_run: bool
) -> list[pd.Timestamp]:
    """Drop incomplete latest signal_price rows; returns the dropped dates."""
    if recent_rows <= 0:
        return []

    signal_path = source_cache_dir / "signal_price.parquet"
    if not signal_path.exists():
        print(f"signal_completeness_check=skipped missing={signal_path}")
        return []

    prices = pd.read_parquet(signal_path).sort_index()
    if prices.empty:
        print(f"signal_completeness_check=skipped empty={signal_path}")
        return []

    recent = prices.tail(recent_rows)
    incomplete_mask = recent.isna().any(axis=1)
    incomplete_dates = list(recent.index[incomplete_mask])
    if not incomplete_dates:
        latest = prices.index.max()
        print(
            "signal_completeness_check=ok "
            f"latest={latest.date()} columns={prices.shape[1]} recent_rows={len(recent)}"
        )
        return []

    for timestamp in incomplete_dates:
        missing = prices.columns[prices.loc[timestamp].isna()].tolist()
        print(
            "signal_completeness_check=drop "
            f"date={timestamp.date()} missing_count={len(missing)} missing={','.join(map(str, missing))}"
        )

    cleaned = prices.drop(index=incomplete_dates)
    if cleaned.empty:
        raise ValueError("Refusing to write empty signal_price.parquet after completeness filtering")

    if dry_run:
        print(
            "signal_completeness_check=dry_run "
            f"would_drop={len(incomplete_dates)} remaining_rows={len(cleaned)}"
        )
        return incomplete_dates

    cleaned.to_parquet(signal_path)
    print(
        "signal_completeness_check=updated "
        f"dropped={len(incomplete_dates)} rows={len(cleaned)} latest={cleaned.index.max().date()}"
    )
    return incomplete_dates


def _build_cache(data: dict[str, Any], cache_dir: Path, *, window: dict[str, str], args: argparse.Namespace) -> None:
    """Download prices and write the profile's cache files into cache_dir."""
    trade_csv = _resolve_path(data["trade_csv"])
    signal_csv = _resolve_path(data["signal_csv"])
    build_trade_price = _coerce_bool(data.get("build_trade_price"), default=True)
    trade_csv.parent.mkdir(parents=True, exist_ok=True)
    signal_csv.parent.mkdir(parents=True, exist_ok=True)

    download_command = _download_command(
        data["tickers"], trade_csv=trade_csv, signal_csv=signal_csv, data=data, signal_only=not build_trade_price, **window
    )

    trade_cache_command = [
        sys.executable,
        "scripts/build_price_only_source_cache.py",
        "--input-csv",
        str(trade_csv),
        "--out-dir",
        str(cache_dir),
        "--output-column-name",
        "trade_price",
        "--write-market-warning",
        "--write-market-meta",
    ]
    signal_cache_command = [
        sys.executable,
        "scripts/build_price_only_source_cache.py",
        "--input-csv",
        str(signal_csv),
        "--out-dir",
        str(cache_dir),
        "--output-column-name",
        "signal_price",
    ]

    _run(download_command, dry_run=args.dry_run)
    if build_trade_price:
        _run(trade_cache_command, dry_run=args.dry_run)
    _run(signal_cache_command, dry_run=args.dry_run)
    dropped_dates = _drop_recent_incomplete_signal_rows(
        cache_dir,
        recent_rows=int(args.recent_completeness_rows),
        dry_run=bool(args.dry_run),
    )
    for name, reference in _reference_tickers(data).items():
        reference_csv = signal_csv.with_name(f"{signal_csv.stem}_{name}.csv")
        _run(
            _download_command(
                reference,
                trade_csv=trade_csv.with_name(f"{trade_csv.stem}_{name}_unused.csv"),
                signal_csv=reference_csv,
                data=data,
                signal_only=True,
                **window,
            ),
            dry_run=args.dry_run,
        )
        _run(
            [
                sys.executable,
                "scripts/build_price_only_source_cache.py",
                "--input-csv",
                str(reference_csv),
                "--out-dir",
                str(cache_dir),
                "--output-column-name",
                name,
            ],
            dry_run=args.dry_run,
        )
        _align_reference_to_signal(cache_dir, name, dropped_dates=dropped_dates, dry_run=bool(args.dry_run))


def main() -> int:
    args = build_parser().parse_args()
    profile_path, _active_payload = resolve_profile_reference(_resolve_path(args.profile_json))
    profile = _read_json(profile_path)
    data = profile.get("data") or {}
    strategy = profile.get("strategy") or {}

    tickers = data.get("tickers") or []
    if not tickers:
        raise ValueError("Profile data.tickers must not be empty")
    source_cache_dir = _resolve_path(strategy["source_cache_dir"])

    period = args.period or data.get("period") or ""
    start = args.start or data.get("start") or ""
    end = args.end or data.get("end") or ""
    _reference_tickers(data)  # Reject a bad profile before any download.
    window = {"period": period, "start": start, "end": end}
    if args.dry_run:
        _build_cache(data, source_cache_dir, window=window, args=args)
    else:
        with staged_cache(source_cache_dir) as stage:
            _build_cache(data, stage, window=window, args=args)
    print(f"updated_source_cache_dir={source_cache_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
