from __future__ import annotations

import csv
import ctypes
import os
import sys
import time
from pathlib import Path
from typing import Iterable

import pandas as pd

from lib.upbit_collector import CandleRow, Market


CSV_ENCODING = "utf-8-sig"


def replace_file(source: Path | str, target: Path | str, *, attempts: int = 6, first_delay: float = 0.1) -> None:
    """Atomic os.replace that retries briefly when Windows denies access.

    On Windows a target held open by another process (antivirus scan, search
    indexer, a concurrent reader) makes os.replace fail with PermissionError.
    The replace stays atomic; only that transient denial is retried with
    doubling delays (0.1 + 0.2 + 0.4 + 0.8 + 1.6 s by default), then raised.
    """
    delay = first_delay
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay *= 2

RESEARCH_MEMORY_LIMIT_GB = 12.0


def limit_research_memory() -> float | None:
    """Cap this process's memory on Windows and return the cap in GB.

    Research and the live jobs share one PC. Without a cap a large backtest can
    use up all system memory, and then any program may fail, live ones too.
    With it the backtest alone stops with a MemoryError. Set
    RESEARCH_MEMORY_LIMIT_GB to change the cap for one run; 0 turns it off.
    """
    limit = float(os.environ.get("RESEARCH_MEMORY_LIMIT_GB") or RESEARCH_MEMORY_LIMIT_GB)
    if sys.platform != "win32" or limit <= 0:
        return None
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("Basic", BasicLimits), ("IoCounters", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    limits = ExtendedLimits()
    limits.Basic.LimitFlags = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    limits.ProcessMemoryLimit = int(limit * 1024 ** 3)
    # The handle stays open: the job must live as long as the process.
    job = kernel.CreateJobObjectW(None, None)
    if not (job and kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
        print(f"[memory] no limit set (Windows error {ctypes.get_last_error()})", file=sys.stderr)
        return None
    return limit


MARKET_COLUMNS = ["market", "korean_name", "english_name", "market_warning"]
CANDLE_COLUMNS = [
    "market",
    "korean_name",
    "english_name",
    "market_warning",
    "date_utc",
    "date_kst",
    "opening_price",
    "high_price",
    "low_price",
    "trade_price",
    "candle_acc_trade_volume",
    "candle_acc_trade_price",
    "timestamp",
]


def write_market_manifest(path: Path, markets: Iterable[Market]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding=CSV_ENCODING) as handle:
        writer = csv.DictWriter(handle, fieldnames=MARKET_COLUMNS)
        writer.writeheader()
        for market in markets:
            writer.writerow(
                {
                    "market": market.market,
                    "korean_name": market.korean_name,
                    "english_name": market.english_name,
                    "market_warning": market.market_warning,
                }
            )


def write_candles_csv(path: Path, rows: Iterable[CandleRow]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    row_count = 0
    with path.open("w", newline="", encoding=CSV_ENCODING) as handle:
        writer = csv.DictWriter(handle, fieldnames=CANDLE_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row.to_dict())
            row_count += 1
    return row_count


def read_candles_csv(path: Path) -> list[CandleRow]:
    with path.open("r", newline="", encoding=CSV_ENCODING) as handle:
        reader = csv.DictReader(handle)
        return [
            CandleRow(
                market=row["market"],
                korean_name=row["korean_name"],
                english_name=row["english_name"],
                market_warning=row["market_warning"],
                date_utc=row["date_utc"],
                date_kst=row["date_kst"],
                opening_price=float(row["opening_price"]),
                high_price=float(row["high_price"]),
                low_price=float(row["low_price"]),
                trade_price=float(row["trade_price"]),
                candle_acc_trade_volume=float(row["candle_acc_trade_volume"]),
                candle_acc_trade_price=float(row["candle_acc_trade_price"]),
                timestamp=(
                    None
                    if row["timestamp"] == ""
                    else int(float(row["timestamp"]))
                ),
            )
            for row in reader
        ]


def read_table_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", newline="", encoding=CSV_ENCODING) as handle:
        return list(csv.DictReader(handle))


def write_table_csv(path: Path, rows: list[dict[str, str]], columns: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if columns is None:
        columns = list(rows[0].keys()) if rows else []
    with path.open("w", newline="", encoding=CSV_ENCODING) as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def read_table(path: Path) -> list[dict[str, str]]:
    if path.suffix.lower() == ".parquet":
        frame = pd.read_parquet(path)
        if frame.empty:
            return []
        frame = frame.where(pd.notna(frame), "")
        records = frame.to_dict(orient="records")
        normalized: list[dict[str, str]] = []
        for record in records:
            normalized.append(
                {
                    str(key): ("" if value is None else str(value))
                    for key, value in record.items()
                }
            )
        return normalized
    return read_table_csv(path)


def write_table(path: Path, rows: list[dict[str, str]], columns: list[str] | None = None) -> None:
    if path.suffix.lower() == ".parquet":
        path.parent.mkdir(parents=True, exist_ok=True)
        if columns is None:
            columns = list(rows[0].keys()) if rows else []
        if rows:
            frame = pd.DataFrame.from_records(rows, columns=columns)
        else:
            frame = pd.DataFrame(columns=columns)
        frame.to_parquet(path, index=False)
        return
    write_table_csv(path, rows, columns)
