"""Index levels from the SQL weights, with the halt rule and (--events) spin-offs and mergers; the published values.

index_check.sql leaves the halt rule and corporate events out. This script takes the SQL weights
(run_index_check.py --weights-out), applies them with its own code and compares the index without events with
the backtest result day by day. With --events its last line is the published index level.

Rule (methodology section 6): a stock with no price or no volume is not traded and keeps its last price.
An order on such a day is done on the next day it trades, unless the next rebalance's order comes first.
A stock whose price ends is sold at its last price on the first day without one. When a halted stock
cannot be sold, the cash for the new weights is short: sales go first, buys go from the smallest, and the
last buys are cut to the cash left, as the backtest program does.

Also printed: the index without the rule (must equal the SQL index, --plain) and, with --spread, the index when the
shortfall is spread over all buys in proportion instead.

With --events (corporate_events.csv) it also computes the index with spin-offs and mergers, which the backtest
program cannot do (it cannot pass a holding from one stock to another). Rule (methodology section 6): on a split,
holders keep the new shares and the remaining parent shares; on a merger, the absorbed stock becomes acquirer shares
at the exchange ratio (or cash). Received shares are held until the next rebalance, and a new weight given to a
stock already merged away goes to its acquirer. value_ratio in the file is what the received shares (or cash) are
worth per old share, at actual (not split-adjusted) closing prices: received shares on `day` over the old share
on `base_day`. Split: base_day = the last halted day before relisting (its total-return price includes dividends
paid during the halt), day = relisting day. Merger: both the absorbed stock's last trade day, or day = the acquirer's
first day if it was new. Until `day` the old stock is held at its last price, also where the table stops its
price earlier (it is not sold as delisted). An order still waiting for a
halted company (a rebalance during the halt) applies on relisting to the part that remains, in proportion to value,
and received shares are kept on top of it.

With --breach (comparison index with the emergency rule, one_page_summary.md): when a stock's weight closes above
the breach weight between rebalances, every stock above the cap is cut back to it, computed from that close and
done --breach-lag trading days later. Breaches until then start no new cut, and a rebalance on the way replaces it.
As in the backtest program, the breach and the cut are decided on the weights the index would have if every stock
traded (the run without the halt rule); the halt rule then applies to those cut orders like to any other.

Rerun this with run_index_check.py whenever the index rules, index_check.sql, corporate_events.csv or the backtest
program's halt handling change. No unit test: without events it must match the backtest program day by day, and
with events it matched an implementation written separately from the rules (2027-01-01). If the index moves back
to the backtest program, remove this file, corporate_events.csv, their lines in configs/public_release_v2.json
and their mentions in methodology.md, value_methodology.md, one_page_summary.md and README.md.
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


def capped(w: np.ndarray, limit: float) -> np.ndarray:
    """Weights summing to 1 with none above limit; the excess goes to the others in proportion (as section 7)."""
    if limit * len(w) < 1.0:
        raise SystemExit(f"{limit:.0%} 상한은 {len(w)}종목으로 맞출 수 없다")
    w = w / w.sum()
    at_cap = np.zeros(len(w), dtype=bool)
    while (w > limit + 1e-12).any():
        at_cap |= w >= limit - 1e-12
        rest = np.where(at_cap, 0.0, w)
        w = np.where(at_cap, limit, rest / rest.sum() * (1.0 - limit * at_cap.sum()))
    return w


def load_events(path: str, days: pd.DatetimeIndex, col: dict) -> dict:
    """Day index -> list of (stock, base day index, [(received stock or -1 for cash, value_ratio)])."""
    e = pd.read_csv(path, dtype={"stock_code": str, "receive": str})
    out = {}
    for (code, base, day), g in e.groupby(["stock_code", "base_day", "day"], sort=False):
        base, day = pd.Timestamp(base), pd.Timestamp(day)
        if day < days[0] or day > days[-1] or base < days[0]:
            continue
        if day not in days or base not in days:
            raise SystemExit(f"{code} {day.date()}: 거래일이 아닌 날짜")
        parts = [(-1 if r == "cash" else col[r], float(m)) for r, m in zip(g["receive"], g["value_ratio"])]
        out.setdefault(days.get_loc(day), []).append((col[code], days.get_loc(base), parts))
    return out


def simulate(price: pd.DataFrame, volume: pd.DataFrame, requests: dict, defer: bool, spread: bool = False,
             events: dict | None = None, breach: float | None = None, breach_cap: float = 0.15, breach_lag: int = 3):
    """Index level (start 1,000) and the list of buys cut for lack of cash."""
    days, n = price.index, price.shape[1]
    px = price.to_numpy()
    finite = np.isfinite(px)
    tradable = finite & (np.nan_to_num(volume.to_numpy(), nan=0.0) > 0)
    last = price.ffill().to_numpy()
    end = np.array([np.flatnonzero(finite[:, j])[-1] if finite[:, j].any() else -1 for j in range(n)])
    for t_event, items in (events or {}).items():
        for j, base, _ in items:
            if not finite[base, j]:
                raise SystemExit(f"{days[base].date()} {price.columns[j]} 기준일 가격이 없다")
            # a stock waiting for its event (e.g. an acquirer listed weeks later) is held at its last price until
            # then even if the table stops its price earlier; otherwise it would be sold as delisted and never convert
            end[j] = max(end[j], t_event - 1)
    units, cash, pending, levels, cuts, breaches = np.zeros(n), 1000.0, {}, [], [], []
    merged = {}   # stock merged away -> stocks it became, for later weights
    breach_day, breach_cut, breach_orders = None, None, {}
    for t in range(len(days)):
        if events and t in events:
            new = units.copy()   # all events of a day read the holdings before that day
            got, remains = np.zeros(n), {}
            for j, base, parts in events[t]:
                held = units[j] * px[base, j]   # the old holding at its last price before the event
                new[j] -= units[j]
                for k, m in parts:
                    if k < 0:
                        cash += held * m
                        continue
                    if not finite[t, k]:
                        raise SystemExit(f"{days[t].date()} {price.columns[k]} 가격이 없어 전환할 수 없다")
                    new[k] += held * m / px[t, k]
                    if k == j:
                        remains[j] = m / sum(x for _, x in parts)
                    else:
                        got[k] += held * m
                if j not in remains:
                    pending.pop(j, None)
                    merged[j] = [k for k, _ in parts if k >= 0]
            units = new
            value = cash + np.nansum(units * last[t])
            for j in [j for j in pending if j in remains or got[j]]:
                pending[j] = pending[j] * remains.get(j, 1.0) + got[j] / value
        for j in np.flatnonzero((units != 0) & (end < t) & ~finite[t]):   # price ended: sold at the last price
            cash += units[j] * last[end[j], j]
            units[j] = 0.0
            pending.pop(j, None)
        request = dict(requests.get(t, {}))
        if request:
            breach_day = None   # a rebalance replaces a cut still waiting
        elif breach_day == t:
            held = np.nan_to_num(units * last[t])
            kept = held * breach_cut   # cash keeps its value like a stock whose price ended (the backtest program)
            total = kept.sum() + cash * breach_cash
            request = {j: kept[j] / total for j in np.flatnonzero(held > 0)}
            breach_orders[t] = request
            breach_day = None
        changed = bool(request)
        if events and request:
            for j in [j for j in request if j in merged]:
                w = request.pop(j)
                for k in merged[j]:   # one acquirer in every merger so far
                    request[k] = request.get(k, 0.0) + w / len(merged[j])
            for j in np.flatnonzero(units != 0):
                request.setdefault(j, 0.0)   # received shares leave at the next rebalance
        for j, target in request.items():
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
        if breach is not None and not changed and breach_day is None:
            # weights over stocks and cash: the backtest program keeps a stock whose price ended at its last value,
            # here it is cash; shares received before the cut (not held today) keep their value (ratio 1)
            held = np.nan_to_num(units * last[t])
            total = held.sum() + max(cash, 0.0)
            if held.sum() > 0 and held.max() / total > breach:
                on = held > 0
                sizes = np.append(held[on], max(cash, 0.0))
                share = sizes / sizes.sum()
                ratio = np.divide(capped(sizes, breach_cap), share, out=np.ones_like(share), where=share > 0)
                cut = np.ones(n)
                cut[on] = ratio[:-1]
                breach_day, breach_cut, breach_cash = t + breach_lag, cut, ratio[-1]
                breaches.append(days[t].date())
    out = pd.Series(levels, index=days)
    out.attrs["breaches"], out.attrs["breach_orders"] = breaches, breach_orders
    return out, cuts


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
    p.add_argument("--events", help="Optional: corporate_events.csv, to also compute the index with splits and mergers")
    p.add_argument("--out", help="Optional: CSV to write the daily levels to")
    p.add_argument("--breach", type=float, help="Optional: emergency rule, e.g. 0.2 (cut to --breach-cap when a weight closes above it)")
    p.add_argument("--breach-cap", type=float, default=0.15, help="Cap the emergency rule cuts back to (default 0.15)")
    p.add_argument("--breach-lag", type=int, default=3, help="Trading days from the breach to the cut (default 3)")
    args = p.parse_args()

    w = pd.read_csv(args.weights, dtype={"stock_code": str})
    codes = sorted(w["stock_code"].unique())
    if args.events:
        e = pd.read_csv(args.events, dtype={"stock_code": str, "receive": str})
        codes = sorted(set(codes) | set(e["stock_code"]) | set(e["receive"]) - {"cash"})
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

    if args.breach is not None and (args.breach <= args.breach_cap or args.breach_lag < 1):
        p.error("--breach must be above --breach-cap and --breach-lag at least 1")
    rule = dict(breach=args.breach, breach_cap=args.breach_cap, breach_lag=args.breach_lag)

    def run(defer: bool, spread: bool = False, events: dict | None = None):
        ideal = simulate(price, volume, requests, defer=False, events=events, **rule)
        if not defer:
            return ideal
        orders = {**requests, **ideal[0].attrs["breach_orders"]}   # breach cuts never fall on a rebalance day
        return simulate(price, volume, orders, defer=True, spread=spread, events=events)

    plain, _ = run(defer=False)
    ruled, cuts = run(defer=True)
    if args.breach is not None:
        print(f"비상 조정 {len(plain.attrs['breaches'])}회 (비중이 {args.breach:.0%}를 넘은 날): "
              + ", ".join(str(d) for d in plain.attrs["breaches"]))
    print(f"규칙 없이 끝값 {plain.iloc[-1]:.4f}")
    if args.plain:
        compare("규칙 없음 대 SQL과 일치한 지수", plain, read_level(args.plain, args.plain_column))
    compare("규칙 적용 대 백테스트", ruled, read_level(args.compare, args.column))
    print(f"현금이 모자라 줄인 매수 {len(cuts)}회")
    for day, code, share in cuts:
        print(f"  {day} {code} 지수의 {share * 100:.3f}%")
    if args.spread:
        spread, _ = run(defer=True, spread=True)
        print(f"부족분을 모든 매수에 비율로 나누면 끝값 {spread.iloc[-1]:.4f} "
              f"(규칙 적용 대비 {(spread.iloc[-1] / ruled.iloc[-1] - 1) * 100:+.3f}%)")
    levels = {"plain": plain, "rule": ruled}
    if args.events:
        events = load_events(args.events, price.index, col)
        both, cuts_e = run(defer=True, events=events)
        years = (both.index[-1] - both.index[0]).days / 365.25
        print(f"분할·합병 반영 끝값 {both.iloc[-1]:.4f} (규칙 적용 대비 {(both.iloc[-1] / ruled.iloc[-1] - 1) * 100:+.3f}%, "
              f"연 {((both.iloc[-1] / 1000) ** (1 / years) - (ruled.iloc[-1] / 1000) ** (1 / years)) * 100:+.3f}%p, "
              f"현금이 모자라 줄인 매수 {len(cuts_e)}회)")
        gap = both / ruled - 1
        day = (gap - gap.shift()).abs().idxmax()
        print(f"  하루 차이가 가장 큰 날 {day.date()} {(gap - gap.shift()).abs().max() * 100:.2f}%p")
        levels["events"] = both
    if args.out:
        pd.DataFrame(levels).to_csv(args.out)


if __name__ == "__main__":
    main()
