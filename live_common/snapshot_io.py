from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def to_float(value: Any) -> float:
    try:
        text = str(value).replace(",", "").strip()
        return float(text) if text else 0.0
    except (TypeError, ValueError):
        return 0.0


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def append_csv(path: Path, row: dict[str, Any], fieldnames: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists()
    with path.open("a", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        if not exists:
            writer.writeheader()
        writer.writerow(row)


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")


def snapshot_paths(out_dir: Path, profile_json: Path) -> dict[str, Path]:
    out_dir = out_dir / profile_json.stem
    return {
        "summary_csv": out_dir / "account_equity_curve.csv",
        "positions_csv": out_dir / "account_positions.csv",
        "snapshots_jsonl": out_dir / "account_snapshots.jsonl",
        "latest_json": out_dir / "latest_account_snapshot.json",
    }
