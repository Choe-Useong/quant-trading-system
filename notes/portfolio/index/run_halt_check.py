"""Check the halted-stock trade-deferral rule of the index, apart from the backtest program.

index_check.sql leaves this rule out. This script takes the SQL weights (run_index_check.py --weights-out),
applies the rule with its own code and compares the index level with the backtest result day by day.

Rule (methodology section 6): a stock with no price or no volume is not traded and keeps its last price.
An order on such a day is done on the next day it trades, unless the next rebalance's order comes first.
A stock whose price ends is sold at its last price on the first day without one. When a halted stock
cannot be sold, the cash for the new weights is short: sales go first, buys go from the smallest, and the
last buys are cut to the cash left, as the backtest program does.

Also printed: the index without the rule (must equal the SQL index, --plain) and, with --spread, the index when the
shortfall is spread over all buys in proportion instead.

Rerun this with run_index_check.py whenever the index rules, index_check.sql or the backtest program's
halt handling change. No unit test: it is a one-command check of published numbers, like run_index_check.py.
If the rule is dropped, remove this file, its line in configs/public_release_v2.json and its mentions in
methodology.md and value_methodology.md.
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd


def load_prices(daily_dir: str, codes: list, end: str):
    frames = []
    for f in sorted(Path(daily_dir).glob("daily_*.parquet")):
        if f.stem[-4:] > end[:4]:
            continue
        d = pd.read_parquet(f, columns=["date", "stock_code", "total_return_close", "volume"])
        d["stock_code"] = d["stock_code"].astype(str)
        frames.append(d[d["stock_code"].isin(codes)])
    d = pd.concat(frames)
    d["date"] = pd.to_datetime(d["date"])
    d = d[d["date"] <= end]
    # every trading day of the table, also days none of these stocks traded
    days = pd.DatetimeIndex(sorted(d["date"].unique()))
    price = d.pivot(index="date", columns="stock_code", values="total_return_close").reindex(index=days, columns=codes)
    volume = d.pivot(index="date", columns="stock_code", values="volume").reindex(index=days, columns=codes)
    return price.where(price > 0), volume


def simulate(price: pd.DataFrame, volume: pd.DataFrame, requests: dict, defer: bool, spread: bool = False):
    """Index level (start 1,000) and the list of buys cut for lack of cash."""
    days, n = price.index, price.shape[1]
    px = price.to_numpy()
    finite = np.isfinite(px)
    tradable = finite & (np.nan_to_num(volume.to_numpy(), nan=0.0) > 0)
    last = price.ffill().to_numpy()
    end = np.array([np.flatnonzero(finite[:, j])[-1] if finite[:, j].any() else -1 for j in range(n)])
    units, cash, pending, levels, cuts = np.zeros(n), 1000.0, {}, [], []
    for t in range(len(days)):
        for j in np.flatnonzero((units != 0) & (end < t) & ~finite[t]):   # price ended: sold at the last price
            cash += units[j] * last[end[j], j]
            units[j] = 0.0
            pending.pop(j, None)
        for j, target in requests.get(t, {}).items():
            if end[j] >= t:
                pending[j] = target   # a newer order replaces one still waiting
        value = cash + np.nansum(units * last[t])
        orders = []
        for j in list(pending):
            if defer and not tradable[t, j]:
                continue
            p = px[t, j] if finite[t, j] else last[t, j]
            orders.append([(pending.pop(j) * value / p - units[j]) * p, j, p])
        need = sum(o[0] for o in orders)
        if spread and need > cash + 1e-12:
            buys = sum(o[0] for o in orders if o[0] > 0)
            k = (buys - (need - cash)) / buys
            for o in orders:
                o[0] = o[0] * k if o[0] > 0 else o[0]
        for amount, j, p in sorted(orders, key=lambda o: o[0]):
            if amount > 0 and amount > cash:
                if amount - max(cash, 0.0) > 1e-9 * value:
                    cuts.append((days[t].date(), price.columns[j], (amount - max(cash, 0.0)) / value))
                amount = max(cash, 0.0)
            cash -= amount
            units[j] += amount / p
        levels.append(cash + np.nansum(units * last[t]))
    return pd.Series(levels, index=days), cuts


def read_level(path: str, column: str | None) -> pd.Series:
    frame = pd.read_parquet(path) if path.endswith(".parquet") else pd.read_csv(path, index_col=0)
    s = frame[column] if column else frame.iloc[:, 0]
    s.index = pd.to_datetime(s.index)
    return s.dropna()


def compare(name: str, ours: pd.Series, other: pd.Series) -> None:
    other = other.loc[ours.index[0]:ours.index[-1]]
    other = other / other.iloc[0] * 1000
    only_ours, only_other = ours.index.difference(other.index), other.index.difference(ours.index)
    print(f"{name}: 날짜 이 계산 {len(ours)}일 · 비교 {len(other)}일 · 이 계산에만 {len(only_ours)} · 비교에만 {len(only_other)}")
    if len(only_ours) or len(only_other) or other.isna().any() or ours.isna().any():
        raise SystemExit("날짜가 맞지 않거나 빈 값이 있어 비교하지 않는다")
    gap = (ours / other.loc[ours.index] - 1).abs()
    print(f"  끝값 이 계산 {ours.iloc[-1]:.4f}  비교 {other.iloc[-1]:.4f}  하루라도 가장 큰 차이 {gap.max():.2e}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--daily-dir", required=True, help="Folder with daily_YYYY.parquet (same tables as run_index_check.py)")
    p.add_argument("--weights", required=True, help="CSV from run_index_check.py --weights-out")
    p.add_argument("--compare", required=True, help="Backtest index with the rule: equity_curve.parquet or a CSV")
    p.add_argument("--column", help="Column of --compare; default: the first")
    p.add_argument("--plain", help="Optional: index without the rule that matched index_check.sql (CSV or parquet)")
    p.add_argument("--plain-column", help="Column of --plain; default: the first")
    p.add_argument("--end", required=True, help="Last day, e.g. 2026-12-22")
    p.add_argument("--spread", action="store_true", help="Also print the index with the shortfall spread over all buys")
    args = p.parse_args()

    w = pd.read_csv(args.weights, dtype={"stock_code": str})
    codes = sorted(w["stock_code"].unique())
    price, volume = load_prices(args.daily_dir, codes, args.end)
    start = pd.Timestamp(w["reset_day"].min())
    price, volume = price.loc[start:], volume.loc[start:]
    col = {c: j for j, c in enumerate(codes)}
    requests, held = {}, set()
    for day, g in w.groupby("reset_day"):
        target = dict(zip(g["stock_code"], g["weight"]))
        target.update({c: 0.0 for c in held - set(target)})   # stocks leaving the index are sold
        requests[price.index.get_loc(pd.Timestamp(day))] = {col[c]: v for c, v in target.items()}
        held = set(g["stock_code"])

    plain, _ = simulate(price, volume, requests, defer=False)
    ruled, cuts = simulate(price, volume, requests, defer=True)
    print(f"규칙 없이 끝값 {plain.iloc[-1]:.4f}")
    if args.plain:
        compare("규칙 없음 대 SQL과 일치한 지수", plain, read_level(args.plain, args.plain_column))
    compare("규칙 적용 대 백테스트", ruled, read_level(args.compare, args.column))
    print(f"현금이 모자라 줄인 매수 {len(cuts)}회")
    for day, code, share in cuts:
        print(f"  {day} {code} 지수의 {share * 100:.3f}%")
    if args.spread:
        spread, _ = simulate(price, volume, requests, defer=True, spread=True)
        print(f"부족분을 모든 매수에 비율로 나누면 끝값 {spread.iloc[-1]:.4f} "
              f"(규칙 적용 대비 {(spread.iloc[-1] / ruled.iloc[-1] - 1) * 100:+.3f}%)")


if __name__ == "__main__":
    main()
