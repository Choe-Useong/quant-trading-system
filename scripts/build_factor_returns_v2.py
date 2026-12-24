#!/usr/bin/env python3
"""Build daily factor returns (Fama-French style sorts) from a v2 wide source cache.

Config driven and not tied to one market: the universe, the size measure, the sort characteristics
and the factors are v2 feature specs and config entries. configs/research/factors_kr_stock_v2.json is
the KOSPI four-factor set (MKT, SMB, HML, UMD). Format: notes/config_reference_research_v2.md "팩터 수익률".

Timing: portfolios are formed on the last trading day of each month (formation date r). Universe,
size, characteristics and weights are read signal_lag_bars rows before r. Portfolio returns
(portfolio_returns):
- v2_engine (default): target weights at r go through the v2 backtest engine (vectorbt, no fees). With
  execution_volume_column the engine defers an order on a bar without a trade and sells a holding whose
  price ends at its last price, as in the strategy backtests (execution_availability).
- buy_and_hold: bought at the close of r at the last known price and held with drifting weights to the
  next formation close, tradability ignored; a price that ends stays as cash.
A factor is a difference of portfolio daily returns, like the published daily Fama-French factors. MKT
is the universe portfolio return minus RF (risk_free_rate converted per bar as in the backtests).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.dataframes import read_wide_frame_from_cache  # noqa: E402
from lib.features_v2 import build_feature_frames_from_cache  # noqa: E402
from lib.spec_io import load_feature_specs_from_payload  # noqa: E402

FACTOR_KINDS = {"small_minus_big", "high_minus_low", "low_minus_high"}
WEIGHTINGS = {"market_cap", "equal"}
REBALANCE_RULES = {"month_end"}
PORTFOLIO_RETURN_MODES = {"v2_engine", "buy_and_hold"}
MARKET_PORTFOLIO = "MARKET"
TIMING_RULE = (
    "formed on the last trading day of each month from values signal_lag_bars rows earlier; target weights at "
    "that close; returns from the v2 engine (orders deferred while untradable, a holding whose price ends sold "
    "at its last price) or buy_and_hold (tradability ignored); factor = difference of portfolio daily returns; "
    "MKT = MARKET - RF"
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build daily factor returns from a v2 wide source cache.")
    parser.add_argument("--config-json", required=True, help="Factor config JSON (see notes/config_reference_research_v2.md)")
    parser.add_argument("--out-dir", default="", help="Override the config out_dir")
    return parser.parse_args()


def _resolve(path: str | Path) -> Path:
    path = Path(path)
    return path if path.is_absolute() else ROOT / path


def validate_config(config: dict) -> dict:
    required = {"source_cache_dir", "return_column", "universe_feature", "size", "sorts", "factors", "feature_spec"}
    missing = required.difference(config)
    if missing:
        raise ValueError(f"factor config is missing keys: {sorted(missing)}")
    weighting = config.get("weighting", "market_cap")
    if weighting not in WEIGHTINGS:
        raise ValueError(f"weighting must be one of {sorted(WEIGHTINGS)}")
    if weighting == "market_cap" and not config.get("weight_feature"):
        raise ValueError("weighting market_cap needs weight_feature")
    if config.get("portfolio_returns", "v2_engine") not in PORTFOLIO_RETURN_MODES:
        raise ValueError(f"portfolio_returns must be one of {sorted(PORTFOLIO_RETURN_MODES)}")
    if config.get("rebalance", "month_end") not in REBALANCE_RULES:
        raise ValueError(f"rebalance must be one of {sorted(REBALANCE_RULES)}")
    if int(config.get("signal_lag_bars", 1)) < 0:
        raise ValueError("signal_lag_bars must be >= 0")
    for name, block in [("size", config["size"]), *[(f"sorts.{k}", v) for k, v in config["sorts"].items()]]:
        breakpoints = block.get("breakpoints")
        if not block.get("feature") or not breakpoints or list(breakpoints) != sorted(breakpoints) \
                or not all(0.0 < float(value) < 1.0 for value in breakpoints):
            raise ValueError(f"{name} needs a feature and increasing breakpoints inside (0, 1)")
        if not 0.0 <= float(block.get("min_valid_fraction", 0.0)) <= 1.0:
            raise ValueError(f"{name} min_valid_fraction must be within [0, 1]")
    names = [factor.get("name") for factor in config["factors"]]
    if len(set(names)) != len(names) or MARKET_PORTFOLIO in names or "RF" in names or "MKT" in names:
        raise ValueError("factor names must be unique and not MKT, RF or MARKET")
    for factor in config["factors"]:
        if factor.get("kind") not in FACTOR_KINDS:
            raise ValueError(f"factor kind must be one of {sorted(FACTOR_KINDS)}: {factor}")
        if factor.get("sort") not in config["sorts"]:
            raise ValueError(f"factor {factor.get('name')} uses an unknown sort {factor.get('sort')}")
    return config


def rebalance_dates(calendar: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Last calendar date of each (year, month)."""
    calendar = pd.DatetimeIndex(calendar)
    if len(calendar) == 0:
        return calendar
    frame = pd.Series(calendar, index=calendar)
    return pd.DatetimeIndex(frame.groupby([calendar.year, calendar.month]).max().to_numpy())


def assign_buckets(values: np.ndarray, valid: np.ndarray, quantiles) -> tuple[np.ndarray, np.ndarray]:
    """Bucket 1..len(quantiles)+1 for valid values (0 elsewhere): v <= q1 -> 1, q1 < v <= q2 -> 2, ...

    Breakpoints are linear-interpolated quantiles of the valid values."""
    buckets = np.zeros(len(values), dtype=int)
    if not valid.any():
        return buckets, np.full(len(quantiles), np.nan)
    breakpoints = np.quantile(values[valid], np.asarray(quantiles, dtype=float))
    buckets[valid] = np.searchsorted(breakpoints, values[valid], side="left") + 1
    return buckets, breakpoints


def size_label(group: int, groups: int) -> str:
    if groups == 2:
        return "S" if group == 1 else "B"
    return f"Z{group}"


def form_portfolios(
    *,
    universe: np.ndarray,
    size: np.ndarray,
    weight: np.ndarray | None,
    characteristics: dict[str, np.ndarray],
    config: dict,
) -> tuple[dict[str, tuple[np.ndarray, np.ndarray]], dict[str, object]]:
    """Portfolios for one formation row: {name: (column positions, weights summing to 1)} and info."""
    eligible = universe & np.isfinite(size) & (size > 0)
    if weight is not None:
        eligible &= np.isfinite(weight) & (weight > 0)
    size_quantiles = config["size"]["breakpoints"]
    size_groups = len(size_quantiles) + 1
    size_bucket, size_breaks = assign_buckets(size, eligible, size_quantiles)

    def members(mask: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        positions = np.flatnonzero(mask)
        raw = np.ones(len(positions)) if weight is None else weight[positions]
        return positions, raw / raw.sum() if len(positions) else raw

    portfolios = {MARKET_PORTFOLIO: members(eligible)}
    info: dict[str, object] = {"universe": int(eligible.sum()), "size_breakpoints": size_breaks.tolist()}
    for sort_name, sort in config["sorts"].items():
        values = characteristics[sort_name]
        valid = eligible & np.isfinite(values)
        if sort.get("exclude_at_or_below") is not None:
            valid &= values > float(sort["exclude_at_or_below"])
        coverage = float(valid.sum() / eligible.sum()) if eligible.any() else 0.0
        info[f"{sort_name}_valid"] = int(valid.sum())
        info[f"{sort_name}_coverage"] = round(coverage, 4)
        if coverage < float(sort.get("min_valid_fraction", 0.0)):
            valid = np.zeros_like(valid)  # too few values for representative breakpoints: no portfolios
        buckets, breaks = assign_buckets(values, valid, sort["breakpoints"])
        info[f"{sort_name}_breakpoints"] = breaks.tolist()
        for group in range(1, size_groups + 1):
            for bucket in range(1, len(sort["breakpoints"]) + 2):
                portfolios[f"{sort_name}_{size_label(group, size_groups)}{bucket}"] = members(
                    valid & (size_bucket == group) & (buckets == bucket))
    return portfolios, info


def holding_returns(prices: np.ndarray, start: int, end: int, positions: np.ndarray, weights: np.ndarray) -> np.ndarray:
    """Daily returns of a buy-and-hold portfolio bought at row start and held through row end.

    prices are forward-filled, so a price that ends stays flat (cash). Returns rows start+1..end."""
    if len(positions) == 0:
        return np.full(end - start, np.nan)
    path = prices[start:end + 1, positions]
    values = (path / path[0]) @ weights
    return values[1:] / values[:-1] - 1.0


def combine_factor(kind: str, sort: str, legs: dict[str, np.ndarray], size_groups: int, char_buckets: int) -> np.ndarray:
    labels = [size_label(group, size_groups) for group in range(1, size_groups + 1)]
    if kind == "small_minus_big":
        small = np.mean([legs[f"{sort}_{labels[0]}{b}"] for b in range(1, char_buckets + 1)], axis=0)
        big = np.mean([legs[f"{sort}_{labels[-1]}{b}"] for b in range(1, char_buckets + 1)], axis=0)
        return small - big
    high = np.mean([legs[f"{sort}_{label}{char_buckets}"] for label in labels], axis=0)
    low = np.mean([legs[f"{sort}_{label}1"] for label in labels], axis=0)
    return high - low if kind == "high_minus_low" else low - high


def factor_legs(kind: str, sort: str, size_groups: int, char_buckets: int) -> list[str]:
    labels = [size_label(group, size_groups) for group in range(1, size_groups + 1)]
    if kind == "small_minus_big":
        return [f"{sort}_{label}{b}" for label in (labels[0], labels[-1]) for b in range(1, char_buckets + 1)]
    return [f"{sort}_{label}{b}" for label in labels for b in (1, char_buckets)]


def formation_rows_for(calendar: pd.DatetimeIndex, config: dict) -> list[int]:
    lag = int(config.get("signal_lag_bars", 1))
    start = pd.Timestamp(config["start"]) if config.get("start") else None
    rows = [calendar.get_loc(date) for date in rebalance_dates(calendar)
            if (start is None or date >= start) and calendar.get_loc(date) >= lag]
    rows = [row for row in rows if row < len(calendar) - 1]  # a formation needs at least one holding day
    if not rows:
        raise ValueError("no formation dates in the cache window")
    return rows


def form_all_portfolios(
    *, prices: pd.DataFrame, frames: dict[str, pd.DataFrame], config: dict,
) -> tuple[list[int], pd.DataFrame, pd.DataFrame]:
    """(formation rows, formation table, members [formation_date, portfolio, market, weight])."""
    lag = int(config.get("signal_lag_bars", 1))
    calendar, columns = prices.index, prices.columns

    def lagged(name: str) -> np.ndarray:
        if name not in frames:
            raise ValueError(f"feature {name} is not built by feature_spec")
        return frames[name].reindex(index=calendar, columns=columns).shift(lag).to_numpy(dtype=float)

    universe = lagged(config["universe_feature"]) == 1.0
    size = lagged(config["size"]["feature"])
    weight = lagged(config["weight_feature"]) if config.get("weighting", "market_cap") == "market_cap" else None
    characteristics = {name: lagged(sort["feature"]) for name, sort in config["sorts"].items()}
    priced = prices.ffill().to_numpy(dtype=float)
    positions = formation_rows_for(calendar, config)
    formation_rows, member_rows = [], []
    for row in positions:
        portfolios, info = form_portfolios(
            universe=universe[row] & np.isfinite(priced[row]) & (priced[row] > 0), size=size[row],
            weight=None if weight is None else weight[row],
            characteristics={name: values[row] for name, values in characteristics.items()}, config=config)
        for name, (cols, weights) in portfolios.items():
            info[f"count_{name}"] = int(len(cols))
            member_rows.extend((calendar[row], name, columns[c], w) for c, w in zip(cols, weights))
        formation_rows.append({"formation_date": calendar[row], "signal_date": calendar[row - lag], **{
            key: (json.dumps(value) if isinstance(value, list) else value) for key, value in info.items()}})
    members = pd.DataFrame(member_rows, columns=["formation_date", "portfolio", "market", "weight"])
    return positions, pd.DataFrame(formation_rows), members


def buy_and_hold_returns(prices: pd.DataFrame, positions: list[int], members: pd.DataFrame) -> pd.DataFrame:
    """Portfolio daily returns ignoring tradability: bought at each formation close at the last known price."""
    calendar, priced = prices.index, prices.ffill().to_numpy(dtype=float)
    column_of = {market: j for j, market in enumerate(prices.columns)}
    out = {}
    for name, group in members.groupby("portfolio"):
        values = np.full(len(calendar), np.nan)
        by_date = {date: rows for date, rows in group.groupby("formation_date")}
        for number, begin in enumerate(positions):
            end = positions[number + 1] if number + 1 < len(positions) else len(calendar) - 1
            rows = by_date.get(calendar[begin])
            if rows is None:
                continue
            cols = rows["market"].map(column_of).to_numpy()
            values[begin + 1:end + 1] = holding_returns(priced, begin, end, cols, rows["weight"].to_numpy(dtype=float))
        out[name] = values
    return pd.DataFrame(out, index=calendar)


def engine_returns(
    prices: pd.DataFrame, positions: list[int], members: pd.DataFrame, *, cache_dir: Path, config: dict,
) -> pd.DataFrame:
    """Portfolio daily returns from the v2 backtest engine (vectorbt, no fees). With execution_volume_column
    the engine defers orders on bars without a trade and sells a holding whose price ends at its last price,
    as in the strategy backtests (execution_availability)."""
    from lib.backtest_engine_v2 import run_backtest_v2
    from lib.vectorbt_adapter import VectorBTSpec
    from lib.performance_v2 import timeframe_to_pandas_freq

    payload: dict[str, object] = {"engine": "vectorbt"}
    if config.get("execution_volume_column"):
        payload["execution_availability"] = {"volume_column": str(config["execution_volume_column"])}
    timeframe = str(config.get("timeframe", "daily"))
    formation_dates = prices.index[positions]
    out = {}
    for name, group in members.groupby("portfolio"):
        markets = sorted(group["market"].unique())
        first = group["formation_date"].min()
        frame = prices.loc[first:, markets]
        target = pd.DataFrame(np.nan, index=frame.index, columns=markets)
        for date in formation_dates[formation_dates >= first]:
            target.loc[date] = 0.0
        for date, rows in group.groupby("formation_date"):
            target.loc[date, rows["market"].to_numpy()] = rows["weight"].to_numpy(dtype=float)
        portfolio = run_backtest_v2(
            frame, target,
            VectorBTSpec(price_column=str(config["return_column"]), init_cash=1e9, fees=0.0, slippage=0.0,
                         freq=timeframe_to_pandas_freq(timeframe)),
            payload=payload, source_cache_dir=cache_dir, timeframe=timeframe)
        out[name] = portfolio.value().pct_change(fill_method=None).iloc[1:]
    return pd.DataFrame(out).reindex(prices.index)


def build_factor_returns(
    *,
    prices: pd.DataFrame,
    frames: dict[str, pd.DataFrame],
    config: dict,
    risk_free: pd.Series | None = None,
    cache_dir: Path | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """(factor daily returns, portfolio daily returns, formation table, members) for prices' calendar.

    risk_free is a per-row return series (None = 0). portfolio_returns v2_engine needs cache_dir."""
    positions, formation, members = form_all_portfolios(prices=prices, frames=frames, config=config)
    calendar = prices.index
    if config.get("portfolio_returns", "v2_engine") == "buy_and_hold":
        legs = buy_and_hold_returns(prices, positions, members)
    else:
        if cache_dir is None:
            raise ValueError("portfolio_returns v2_engine needs the source cache directory")
        legs = engine_returns(prices, positions, members, cache_dir=cache_dir, config=config)
    out_index = calendar[positions[0] + 1:]
    size_groups = len(config["size"]["breakpoints"]) + 1
    min_stocks = int(config.get("min_portfolio_stocks", 1))
    period_of_row = np.full(len(calendar), -1)
    for number, begin in enumerate(positions):
        end = positions[number + 1] if number + 1 < len(positions) else len(calendar) - 1
        period_of_row[begin + 1:end + 1] = number
    names = [column for column in formation.columns if column.startswith("count_")]
    counts = formation[names].to_numpy()
    row_counts = pd.DataFrame(np.where(period_of_row[:, None] >= 0, counts[np.maximum(period_of_row, 0)], 0),
                              index=calendar, columns=[name[len("count_"):] for name in names])
    legs = legs.reindex(columns=row_counts.columns).where(row_counts > 0)
    factor_returns = {}
    for factor in config["factors"]:
        char_buckets = len(config["sorts"][factor["sort"]]["breakpoints"]) + 1
        needed = factor_legs(factor["kind"], factor["sort"], size_groups, char_buckets)
        values = combine_factor(factor["kind"], factor["sort"], {leg: legs[leg].to_numpy() for leg in needed},
                                size_groups, char_buckets)
        enough = (row_counts[needed].min(axis=1) >= min_stocks).to_numpy()
        factor_returns[factor["name"]] = pd.Series(np.where(enough, values, np.nan), index=calendar)
    portfolio_frame = legs.loc[out_index]
    rf = pd.Series(0.0, index=out_index) if risk_free is None else risk_free.reindex(out_index).astype(float)
    factor_frame = pd.DataFrame({"MKT": portfolio_frame[MARKET_PORTFOLIO] - rf,
                                 **{name: series.loc[out_index] for name, series in factor_returns.items()},
                                 "RF": rf}, index=out_index)
    factor_frame.index.name = portfolio_frame.index.name = "date"
    return factor_frame, portfolio_frame, formation, members


def monthly_compound(daily: pd.DataFrame) -> pd.DataFrame:
    grouped = (1.0 + daily).groupby([daily.index.year, daily.index.month])
    monthly = grouped.prod(min_count=1) - 1.0
    counts = daily.notna().groupby([daily.index.year, daily.index.month]).sum()
    return monthly.where(counts > 0)


def summarize(factors: pd.DataFrame, periods_per_year: int) -> dict[str, object]:
    monthly = monthly_compound(factors)
    out = {}
    for name in factors.columns:
        daily = factors[name].dropna()
        months = monthly[name].dropna()
        if daily.empty:
            out[name] = {"days": 0}
            continue
        years = len(daily) / periods_per_year
        out[name] = {
            "first_date": daily.index[0].date().isoformat(),
            "last_date": daily.index[-1].date().isoformat(),
            "days": int(len(daily)),
            "months": int(len(months)),
            "annualized_mean_pct": round(float(daily.mean() * periods_per_year * 100), 4),
            "annualized_vol_pct": round(float(daily.std(ddof=1) * np.sqrt(periods_per_year) * 100), 4),
            "compound_annual_return_pct": round(float((np.prod(1.0 + daily) ** (1.0 / years) - 1.0) * 100), 4),
            "monthly_mean_t": round(float(months.mean() / (months.std(ddof=1) / np.sqrt(len(months)))), 4)
            if len(months) > 2 else None,
        }
    return {"factors": out, "monthly_correlation": monthly.corr().round(4).to_dict()}


def compare_market_with_index(market: pd.Series, index_level: pd.Series, periods_per_year: int) -> dict[str, object]:
    index_returns = index_level.reindex(market.index).ffill().pct_change(fill_method=None)
    both = pd.concat([market.rename("market"), index_returns.rename("index")], axis=1).dropna()
    if len(both) < 2:
        return {"observations": int(len(both))}
    logs = np.log1p(both)
    years = len(both) / periods_per_year
    return {
        "start": both.index[0].date().isoformat(),
        "end": both.index[-1].date().isoformat(),
        "observations": int(len(both)),
        "market_log_return_pct_per_year": round(float(logs["market"].sum() / years * 100), 4),
        "index_log_return_pct_per_year": round(float(logs["index"].sum() / years * 100), 4),
        "daily_correlation": round(float(both["market"].corr(both["index"])), 4),
        "tracking_error_annualized_pct": round(float((logs["market"] - logs["index"]).std() * np.sqrt(periods_per_year) * 100), 4),
    }


def main() -> int:
    args = parse_args()
    config_path = _resolve(args.config_json)
    config = validate_config(json.loads(config_path.read_text(encoding="utf-8")))
    cache_dir = _resolve(config["source_cache_dir"])
    out_dir = _resolve(args.out_dir or config.get("out_dir") or "data/factors/output")
    periods_per_year = int(config.get("periods_per_year", 252))

    prices = read_wide_frame_from_cache(cache_dir, str(config["return_column"]))
    prices = prices.sort_index()
    if prices.empty:
        raise SystemExit(f"{config['return_column']} is empty in {cache_dir}")
    if ((prices <= 0) & prices.notna()).any().any():
        raise ValueError(f"{config['return_column']} has non-positive prices")
    frames = build_feature_frames_from_cache(cache_dir, load_feature_specs_from_payload(config["feature_spec"]))
    from lib.performance_v2 import resolve_risk_free_returns

    risk_free, risk_free_stats = resolve_risk_free_returns(config.get("risk_free_rate"), prices.index, periods_per_year)
    factors, portfolios, formation, members = build_factor_returns(
        prices=prices, frames=frames, config=config, risk_free=risk_free, cache_dir=cache_dir)

    out_dir.mkdir(parents=True, exist_ok=True)
    factors.to_csv(out_dir / "factor_returns_daily.csv", float_format="%.10g")
    portfolios.to_csv(out_dir / "portfolio_returns_daily.csv", float_format="%.10g")
    formation.to_csv(out_dir / "portfolio_formation.csv", index=False)
    members.to_parquet(out_dir / "portfolio_members.parquet", index=False)
    count_columns = [column for column in formation.columns if column.startswith("count_")]
    report = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "config": str(config_path),
        "source_cache_dir": str(cache_dir),
        "return_column": config["return_column"],
        "weighting": config.get("weighting", "market_cap"),
        "portfolio_returns": config.get("portfolio_returns", "v2_engine"),
        "execution_volume_column": config.get("execution_volume_column"),
        "signal_lag_bars": int(config.get("signal_lag_bars", 1)),
        "timing_rule": TIMING_RULE,
        "risk_free": {key: (value if isinstance(value, (str, int, float)) else str(value))
                      for key, value in risk_free_stats.items()},
        "formation_dates": int(len(formation)),
        "first_formation": formation["formation_date"].min().date().isoformat(),
        "last_formation": formation["formation_date"].max().date().isoformat(),
        "output_rows": int(len(factors)),
        "universe_count": formation["universe"].describe()[["min", "50%", "max"]].round(1).to_dict(),
        "portfolio_count_min_when_formed": formation[count_columns].where(formation[count_columns] > 0)
        .min().fillna(0).astype(int).to_dict(),
        "portfolio_count_median_when_formed": formation[count_columns].where(formation[count_columns] > 0)
        .median().fillna(0).to_dict(),
        "formations_without_portfolio": (formation[count_columns] == 0).sum().astype(int).to_dict(),
        **summarize(factors, periods_per_year),
    }
    compare = config.get("compare_index")
    if compare:
        level = pd.read_parquet(cache_dir / f"{compare['frame']}.parquet")[compare["column"]]
        level.index = pd.to_datetime(level.index)
        report["market_vs_index"] = {
            "index": f"{compare['frame']}:{compare['column']}",
            **compare_market_with_index(portfolios[MARKET_PORTFOLIO], level, periods_per_year),
        }
    (out_dir / "factor_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote factor returns to {out_dir} ({len(factors)} rows, {len(formation)} formations)")
    for name, stats in report["factors"].items():
        print(name, {key: stats.get(key) for key in ("first_date", "annualized_mean_pct", "annualized_vol_pct",
                                                    "monthly_mean_t")})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
