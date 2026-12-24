#!/usr/bin/env python3
"""All live accounts on one screen: value, cash, holdings, drop from the high, and what looks wrong.

Read-only: it reads the files the live jobs already save, needs no key and no network, and writes
nothing. Amounts are shown on this PC only; Telegram and mail keep leaving them out.

  py -X utf8 live_common/account_overview.py [--usdkrw 1380] [--json]
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from live_common.order_guard import review_warnings
from live_common.snapshot_io import read_json, to_float

BINANCE_DIR = Path("data/futures/binance/live")
USDT_CANDLES = BINANCE_DIR / "krw_daily/upbit/daily/KRW-USDT.csv"
STOCK_ACCOUNTS = [
    # name, folder, currency, equity column
    ("국내 ETF (ISA)", "kr_stock_live", "KRW", "total_eval_krw"),
    ("미국 ETF", "us_stock_live", "USD", "estimated_total_usd"),
]
# Stock accounts are saved once per trading day, so a weekend and a holiday still pass.
MAX_AGE_HOURS = {"stock": 24 * 5, "binance": 3}


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _time(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    return value if value.tzinfo else value.astimezone()


def _account(name: str, currency: str, kind: str, curve: list[tuple[datetime, float]], *, now: datetime) -> dict[str, Any]:
    """curve: (time, account value) in time order. Deposits and withdrawals are not taken out of it."""
    curve = [(when, value) for when, value in curve if value > 0]
    if not curve:
        raise ValueError("저장된 계좌 금액이 없음")
    updated, equity = curve[-1]
    earlier = [value for when, value in curve if when.astimezone().date() < updated.astimezone().date()]
    age_hours = (now - updated).total_seconds() / 3600
    warnings = []
    if age_hours > MAX_AGE_HOURS[kind]:
        warnings.append(f"기록이 {age_hours / 24:.1f}일 전 것")
    return {
        "name": name,
        "currency": currency,
        "equity": equity,
        "updated_at": updated.astimezone().isoformat(timespec="minutes"),
        "change_from_previous_day": equity / earlier[-1] - 1 if earlier else None,
        "drop_from_high": equity / max(value for _, value in curve) - 1,
        "curve_start": curve[0][0].astimezone().date().isoformat(),
        "warnings": warnings,
    }


def stock_account(root: Path, name: str, folder: str, currency: str, equity_column: str, *, now: datetime) -> dict[str, Any]:
    """The active profile's account; earlier profiles of the same folder traded the same account."""
    active = read_json(root / folder / "configs/active_profile.json")
    profile = Path(str(active["profile_json"]).replace("\\", "/")).stem
    base = root / folder / ".cache/performance"
    snapshot = read_json(base / profile / "latest_account_snapshot.json")
    curve = sorted(
        (_time(row["created_at"]), to_float(row.get(equity_column)))
        for path in base.glob("*/account_equity_curve.csv")
        for row in _read_csv(path)
        if row.get("account") == snapshot.get("account")
    )
    account = _account(name, currency, "stock", curve, now=now)
    unit = currency.lower()
    equity = account["equity"]
    positions = [
        {"symbol": str(row.get("name") or row["symbol"]), "value": to_float(row.get(f"value_{unit}"))}
        for row in snapshot.get("positions") or []
    ]
    long_value = sum(row["value"] for row in positions)
    if snapshot.get("run_exit_code"):
        account["warnings"].append("마지막 실행이 오류로 끝남")
    account.update(
        strategy=profile, long=long_value / equity, short=0.0, cash=max(1 - long_value / equity, 0.0), positions=positions
    )
    account["warnings"] += _stock_run_warnings(root / folder / ".cache/runs" / profile / "auto")
    return account


def _stock_run_warnings(run_dir: Path) -> list[str]:
    warnings = []
    state_path = run_dir / "auto_state.json"
    state = read_json(state_path) if state_path.exists() else {}
    if str(state.get("phase") or "idle") not in {"idle", "done"}:
        warnings.append(f"끝나지 않은 주문이 있음 ({state['phase']})")
    reports = sorted(run_dir.glob("*_execution.json"))
    if reports:
        warnings += review_warnings(read_json(reports[-1]).get("order_guard"))
    return warnings


def binance_account(root: Path, *, now: datetime) -> dict[str, Any]:
    """Market values use the last saved close, so they lag the exchange by up to an hour."""
    import pandas as pd

    folder = root / BINANCE_DIR / "exchange/live"
    curve = sorted(
        (_time(row["run_at_utc"]), to_float(row["margin_balance_after"])) for row in _read_csv(folder / "exchange_runs.csv")
    )
    account = _account("바이낸스 선물", "USDT", "binance", curve, now=now)
    state = read_json(folder / "exchange_state.json")
    book, steps = state["plan_account"], state["plan_amount_steps"]
    lots = {market: size for market, size in zip(book["markets"], book["lots"], strict=True) if size}
    prices = pd.read_parquet(root / BINANCE_DIR / "1h/trade_price.parquet", columns=sorted(lots)).ffill().iloc[-1]
    positions = [
        {"symbol": market.split("/")[0], "value": size * float(steps[market]) * float(prices[market])}
        for market, size in lots.items()
    ]
    unpriced = [row["symbol"] for row in positions if row["value"] != row["value"]]
    positions = [row for row in positions if row["value"] == row["value"]]
    if unpriced:
        account["warnings"].append(f"가격이 없어 뺀 종목: {', '.join(unpriced)}")
    if (folder / "STOP").exists():
        account["warnings"].append("STOP 파일이 있어 주문이 멈춰 있음")
    account.update(
        strategy=str(state.get("run_name") or ""),
        long=sum(row["value"] for row in positions if row["value"] > 0) / account["equity"],
        short=-sum(row["value"] for row in positions if row["value"] < 0) / account["equity"],
        cash=None,
        positions=positions,
    )
    account["warnings"] += review_warnings(state.get("order_guard"))
    return account


def _usdkrw(root: Path, override: float | None) -> tuple[float | None, str]:
    if override:
        return override, "직접 입력"
    path = root / USDT_CANDLES
    if not path.exists():
        return None, ""
    row = _read_csv(path)[-1]
    return float(row["trade_price"]), f"업비트 USDT {row['date_kst'][:10]}"


def build_overview(root: Path, *, usdkrw: float | None = None, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    readers = [
        (name, lambda name=name, rest=rest: stock_account(root, name, *rest, now=now)) for name, *rest in STOCK_ACCOUNTS
    ] + [("바이낸스 선물", lambda: binance_account(root, now=now))]
    accounts, errors = [], []
    for name, read in readers:
        try:
            accounts.append(read())
        except Exception as exc:  # One unreadable account must not hide the others.
            errors.append(f"{name}: 읽지 못함 ({type(exc).__name__}: {exc})")
    rate, rate_source = _usdkrw(root, usdkrw)
    total = None
    if rate and accounts and not errors:
        values = [row["equity"] * (1.0 if row["currency"] == "KRW" else rate) for row in accounts]
        total = {
            "equity_krw": sum(values),
            "usdkrw": rate,
            "usdkrw_source": rate_source,
            "shares": {row["name"]: value / sum(values) for row, value in zip(accounts, values, strict=True)},
            "long": sum(row["long"] * value for row, value in zip(accounts, values, strict=True)) / sum(values),
            "short": sum(row["short"] * value for row, value in zip(accounts, values, strict=True)) / sum(values),
        }
    return {"accounts": accounts, "total": total, "errors": errors}


def _money(value: float, currency: str) -> str:
    return f"{value:,.0f}원" if currency == "KRW" else f"{value:,.2f} {currency}"


def _pct(value: float | None, *, sign: bool = False) -> str:
    return "-" if value is None else f"{value:{'+' if sign else ''}.1%}"


def render(overview: dict[str, Any], *, top: int = 5) -> str:
    lines = []
    total = overview["total"]
    if total:
        shares = " · ".join(f"{name} {share:.0%}" for name, share in total["shares"].items())
        lines += [
            f"전체 {total['equity_krw']:,.0f}원  (1달러 {total['usdkrw']:,.0f}원, {total['usdkrw_source']})",
            f"  {shares}",
            f"  전체 자산 대비 매수 {_pct(total['long'])} · 매도 {_pct(total['short'])}",
            "",
        ]
    elif not overview["errors"]:
        lines += ["환율 자료가 없어 전체 합계를 내지 않음 (--usdkrw 로 입력)", ""]
    for row in overview["accounts"]:
        exposure = f"매수 {_pct(row['long'])}" + (f" · 매도 {_pct(row['short'])}" if row["short"] else "")
        if row["cash"] is not None:
            exposure += f" · 현금 {_pct(row['cash'])}"
        lines += [
            f"{row['name']}  {_money(row['equity'], row['currency'])}  ({row['updated_at'][:16].replace('T', ' ')})",
            f"  전날보다 {_pct(row['change_from_previous_day'], sign=True)} · 최고점보다 {_pct(row['drop_from_high'], sign=True)}"
            f" ({row['curve_start']}부터, 입출금 포함)",
            f"  {exposure}",
        ]
        held = sorted(row["positions"], key=lambda item: -abs(item["value"]))
        if held:
            names = ", ".join(f"{item['symbol']} {item['value'] / row['equity']:.1%}" for item in held[:top])
            lines.append(f"  보유 {len(held)}개: {names}" + (" …" if len(held) > top else ""))
        lines += [f"  ! {warning}" for warning in row["warnings"]]
        lines.append("")
    lines += [f"! {error}" for error in overview["errors"]]
    return "\n".join(lines).rstrip()


def main() -> int:
    parser = argparse.ArgumentParser(description="Show all live accounts from saved files (read-only).")
    parser.add_argument("--root", type=Path, default=ROOT_DIR, help="Folder the live jobs run from.")
    parser.add_argument("--usdkrw", type=float, default=None, help="Exchange rate for the total.")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    overview = build_overview(args.root, usdkrw=args.usdkrw)
    print(json.dumps(overview, ensure_ascii=False, indent=2) if args.json else render(overview))
    return 1 if overview["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
