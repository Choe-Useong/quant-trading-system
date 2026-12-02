#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Same total-return chain and price check as the KR ETF cache (DATA-020).
from scripts.kr_etfs.build_kr_etf_source_cache import (  # noqa: E402
    compute_total_return_price,
    evaluate_distributions,
    map_distribution_bars,
)

DEFAULT_RAW_DIR = ROOT / "data" / "kr_stocks" / "raw"
DEFAULT_OUT_DIR = ROOT / "data" / "stocks_cache" / "kr_stock_daily"
INDEX_PRICE_FILE = "index_price.parquet"
DEFAULT_ETF_INDEX_RAW = ROOT / "data" / "kr_etfs" / "raw" / "ohlcv_pykrx.parquet"
INDUSTRY_FREQUENCIES = {"monthly", "weekly", "daily"}
CLOSE_SOURCES = {
    # trade_price file, and where market_cap / amount / volume / market labels come from
    "fdr": ("close_fdr.parquet", "marcap_daily.parquet"),
    "krx": ("close_krx_adj.parquet", "krx_price_daily.parquet"),
}

MARCAP_VALUE_COLUMNS = {
    "market_cap": "Marcap",
    "candle_acc_trade_price": "Amount",
    "candle_acc_trade_volume": "Volume",
}

MARKET_CODE_MAP = {
    "KOSPI": 1.0,
    "KOSDAQ": 2.0,
    "KOSDAQ GLOBAL": 3.0,
}

# Cash dividends for total_return_price (DATA-023).
DIVIDEND_FILE = "fundamental_stock_dividends.parquet"
ISIN_MAP_FILE = "krx_isin_map.parquet"
CASH_DIVIDEND_KINDS = {"02", "03"}  # 현금배당, 동시배당 (the cash part of a cash + stock dividend)
COMMON_SHARE_CLASS = "0101"
DIVIDEND_MARKET_CODES = {"KOSPI": (1.0,), "KOSDAQ": (2.0, 3.0)}
ZERO_AMOUNT_RECENT_DAYS = 120
DIVIDEND_REPORT_LIMIT = 300
EX_DATE_RULE = (
    "ex-date = the trading day before the last trading day on or before the record date (T+2 settlement); "
    "days after the cache calendar are taken as weekdays"
)
STOCK_PRICE_CHECK_RULE = (
    "share = amount / previous close; excess = stock return - market index return (KOSPI or KOSDAQ by "
    "market_code); checks as the KR ETF cache. Not confirmed by the price is kept (applied_unconfirmed): "
    "year-end dividends are decided after the ex-date, so the ex-date drop often reflects only the expected "
    "amount. Excluded only when not confirmed and share > 30% (excluded_implausible)."
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a v2 wide source cache for Korean stocks from raw marcap/FDR or KRX caches."
    )
    parser.add_argument("--raw-dir", default=str(DEFAULT_RAW_DIR))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument(
        "--close-source",
        choices=sorted(CLOSE_SOURCES),
        default="krx",
        help=(
            "trade_price source (default krx; DATA-017/018/019). fdr: close_fdr.parquet (FinanceDataReader/Naver adjusted close) with marcap_daily "
            "values. krx: close_krx_adj.parquet (KRX regular-session close adjusted by KRX base prices) with "
            "krx_price_daily values; build both with build_kr_stock_raw_cache.py --include-krx-price."
        ),
    )
    parser.add_argument("--start", default="")
    parser.add_argument("--end", default="")
    parser.add_argument(
        "--markets",
        default="",
        help="Optional comma-separated Market allow-list, for example KOSPI,KOSDAQ,KOSDAQ GLOBAL.",
    )
    parser.add_argument(
        "--include-industry",
        action="store_true",
        help="Add a sparse point-in-time industry_id frame from the selected raw industry cache.",
    )
    parser.add_argument(
        "--industry-frequency",
        choices=sorted(INDUSTRY_FREQUENCIES),
        default="monthly",
        help="Raw KRX industry snapshot frequency.",
    )
    parser.add_argument(
        "--etf-index-columns",
        default="",
        help="Optional NAME=ETF_SYMBOL pairs added to index_price from the ETF raw index value, "
        "for example KOSPI200=069500.",
    )
    parser.add_argument("--etf-index-raw", default=str(DEFAULT_ETF_INDEX_RAW))
    parser.add_argument("--etf-index-value-column", default="IndexValue")
    parser.add_argument(
        "--include-total-return",
        action="store_true",
        help=(
            f"Write total_return_price (trade_price with cash dividends reinvested on the ex-date close) from "
            f"{DIVIDEND_FILE} and {ISIN_MAP_FILE}. Needs --close-source krx."
        ),
    )
    parser.add_argument(
        "--total-return-index-columns",
        default="",
        help=(
            "Optional NAME=PRICE_COLUMN:ETF_SYMBOL:MARKET items added to index_price, for example "
            "KOSPI200_TR=KOSPI200:278530:KOSPI. Values are the TR index published with the ETF quote; dates "
            "before its first value are chained back from it with the PRICE_COLUMN return plus the "
            "cap-weighted dividend yield of MARKET (KOSPI or KOSDAQ) stocks. Needs --include-total-return."
        ),
    )
    return parser.parse_args()


def _resolve(path: str | Path) -> Path:
    path = Path(path)
    return path if path.is_absolute() else ROOT / path


def _normalize_code(value: object) -> str:
    return str(value).strip().upper().zfill(6)


def _industry_file(frequency: str) -> str:
    normalized = str(frequency).strip().lower()
    if normalized not in INDUSTRY_FREQUENCIES:
        raise ValueError(f"Unsupported industry frequency: {frequency}")
    return f"industry_{normalized}.parquet"


def _date_filter_index(index: pd.DatetimeIndex, start: str, end: str) -> pd.DatetimeIndex:
    mask = pd.Series(True, index=index)
    if start:
        mask &= index >= pd.Timestamp(start).normalize()
    if end:
        mask &= index <= pd.Timestamp(end).normalize()
    return index[mask.to_numpy()]


def _load_close(path: Path, start: str, end: str) -> pd.DataFrame:
    close = pd.read_parquet(path)
    close.index = pd.to_datetime(close.index).normalize()
    close.columns = [_normalize_code(column) for column in close.columns]
    close = close[~close.index.duplicated(keep="last")].sort_index()
    close = close.loc[:, ~pd.Index(close.columns).duplicated()]
    close = close.reindex(columns=sorted(close.columns))
    selected_index = _date_filter_index(close.index, start, end)
    close = close.loc[selected_index]
    close = close.apply(pd.to_numeric, errors="coerce")
    close = close.dropna(axis=1, how="all")
    return close


def _load_index_price(path: Path, start: str, end: str) -> pd.DataFrame:
    index_price = pd.read_parquet(path)
    index_price.index = pd.to_datetime(index_price.index).normalize()
    index_price.columns = [str(column).strip().upper() for column in index_price.columns]
    index_price = index_price[~index_price.index.duplicated(keep="last")].sort_index()
    index_price = index_price.loc[:, ~pd.Index(index_price.columns).duplicated()]
    index_price = index_price.reindex(columns=sorted(index_price.columns))
    selected_index = _date_filter_index(index_price.index, start, end)
    index_price = index_price.loc[selected_index]
    index_price = index_price.apply(pd.to_numeric, errors="coerce")
    return index_price.dropna(axis=1, how="all")


def _load_marcap(path: Path, start: str, end: str, columns: list[str]) -> pd.DataFrame:
    required = sorted(set(["Date", "Code", "Name", "Market", *columns]))
    marcap = pd.read_parquet(path, columns=required)
    marcap["Date"] = pd.to_datetime(marcap["Date"]).dt.normalize()
    marcap["Code"] = marcap["Code"].map(_normalize_code)
    marcap["Name"] = marcap["Name"].fillna("").astype(str)
    marcap["Market"] = marcap["Market"].fillna("").astype(str).str.upper()
    if start:
        marcap = marcap[marcap["Date"] >= pd.Timestamp(start).normalize()]
    if end:
        marcap = marcap[marcap["Date"] <= pd.Timestamp(end).normalize()]
    return marcap


def _load_industry(
    path: Path,
    *,
    start: str,
    end: str,
    index: pd.DatetimeIndex,
    columns: pd.Index,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    required = ["Date", "Code", "Industry"]
    industry = pd.read_parquet(path, columns=required)
    industry["Date"] = pd.to_datetime(industry["Date"]).dt.normalize()
    industry["Code"] = industry["Code"].map(_normalize_code)
    industry["Industry"] = industry["Industry"].fillna("").astype(str).str.strip()
    if start:
        industry = industry[industry["Date"] >= pd.Timestamp(start).normalize()]
    if end:
        industry = industry[industry["Date"] <= pd.Timestamp(end).normalize()]
    industry = industry[
        industry["Industry"].astype(bool)
        & industry["Code"].isin(columns)
        & industry["Date"].isin(index)
    ].copy()
    labels = sorted(industry["Industry"].unique())
    label_to_id = {label: identifier for identifier, label in enumerate(labels, start=1)}
    label_frame = pd.DataFrame(
        {
            "industry_id": list(range(1, len(labels) + 1)),
            "industry_name": labels,
        }
    )
    if industry.empty:
        return (
            pd.DataFrame(index=index, columns=columns, dtype="float64"),
            label_frame,
        )
    industry["industry_id"] = industry["Industry"].map(label_to_id).astype("float64")
    frame = (
        industry.pivot_table(
            index="Date",
            columns="Code",
            values="industry_id",
            aggfunc="last",
        )
        .sort_index()
        .sort_index(axis=1)
        .reindex(index=index, columns=columns)
    )
    return frame.astype("float64"), label_frame


def _parse_markets(raw: str) -> set[str] | None:
    values = {item.strip().upper() for item in raw.split(",") if item.strip()}
    return values or None


def _pivot_marcap(
    marcap: pd.DataFrame,
    *,
    value_column: str,
    index: pd.DatetimeIndex,
    columns: pd.Index,
) -> pd.DataFrame:
    if marcap.empty:
        return pd.DataFrame(index=index, columns=columns, dtype="float64")
    frame = (
        marcap.pivot_table(
            index="Date",
            columns="Code",
            values=value_column,
            aggfunc="last",
        )
        .sort_index()
        .sort_index(axis=1)
    )
    frame = frame.reindex(index=index, columns=columns)
    return frame.apply(pd.to_numeric, errors="coerce")


def _pivot_market_code(
    marcap: pd.DataFrame,
    *,
    index: pd.DatetimeIndex,
    columns: pd.Index,
) -> pd.DataFrame:
    if marcap.empty:
        return pd.DataFrame(index=index, columns=columns, dtype="float64")
    coded = marcap[["Date", "Code", "Market"]].copy()
    coded["market_code"] = coded["Market"].map(MARKET_CODE_MAP)
    coded = coded.dropna(subset=["market_code"])
    if coded.empty:
        return pd.DataFrame(index=index, columns=columns, dtype="float64")
    frame = (
        coded.pivot_table(
            index="Date",
            columns="Code",
            values="market_code",
            aggfunc="last",
        )
        .sort_index()
        .sort_index(axis=1)
    )
    return frame.reindex(index=index, columns=columns).astype("float64")


def _load_krx_marcap(raw_dir: Path, start: str, end: str, columns: list[str]) -> pd.DataFrame:
    """krx_price_daily rows in the marcap layout; names come from marcap_daily when it has the code."""
    marcap = pd.read_parquet(raw_dir / CLOSE_SOURCES["krx"][1], columns=["Date", "Code", "Market", *columns])
    marcap["Date"] = pd.to_datetime(marcap["Date"]).dt.normalize()
    marcap["Code"] = marcap["Code"].astype(str).map(_normalize_code)
    marcap["Market"] = marcap["Market"].astype(str).str.upper()
    if start:
        marcap = marcap[marcap["Date"] >= pd.Timestamp(start).normalize()]
    if end:
        marcap = marcap[marcap["Date"] <= pd.Timestamp(end).normalize()]
    names = pd.Series(dtype=str)
    names_path = raw_dir / CLOSE_SOURCES["fdr"][1]
    if names_path.exists():
        named = pd.read_parquet(names_path, columns=["Date", "Code", "Name"])
        named["Code"] = named["Code"].map(_normalize_code)
        named = named[named["Name"].fillna("").astype(str).str.len() > 0]
        names = named.sort_values("Date").drop_duplicates("Code", keep="last").set_index("Code")["Name"].astype(str)
    marcap["Name"] = marcap["Code"].map(names).fillna("").astype(str)
    return marcap


def _build_market_meta(marcap: pd.DataFrame, columns: pd.Index) -> pd.DataFrame:
    if marcap.empty:
        latest = pd.DataFrame(columns=["Code", "Name", "Market"])
    else:
        latest = (
            marcap.sort_values(["Date", "Code"])
            .drop_duplicates(subset=["Code"], keep="last")[["Code", "Name", "Market"]]
            .set_index("Code")
        )
    rows = []
    for code in columns:
        row = latest.loc[code] if code in latest.index else None
        name = str(row["Name"]) if row is not None else code
        market_name = str(row["Market"]) if row is not None else ""
        rows.append(
            {
                "market": code,
                "korean_name": name or code,
                "english_name": market_name or code,
                "market_warning": "NONE",
            }
        )
    return pd.DataFrame(rows)


def _parse_etf_index_columns(raw: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for item in [part.strip() for part in str(raw or "").split(",") if part.strip()]:
        name, separator, symbol = item.partition("=")
        name, symbol = name.strip().upper(), symbol.strip()
        if not separator or not name or not symbol or name in mapping:
            raise ValueError(f"Invalid --etf-index-columns item: {item}")
        mapping[name] = _normalize_code(symbol)
    return mapping


def _load_etf_index_columns(
    path: Path, mapping: dict[str, str], value_column: str, index: pd.DatetimeIndex,
) -> tuple[pd.DataFrame, dict[str, dict]]:
    """Index values published with ETF prices (e.g. pykrx IndexValue), aligned to cache dates.

    Missing cache dates stay NaN; nothing is forward-filled.
    """
    if not path.exists():
        raise FileNotFoundError(path)
    raw = pd.read_parquet(path, columns=["Date", "Symbol", value_column])
    raw["Symbol"] = raw["Symbol"].map(_normalize_code)
    columns, sources = {}, {}
    for name, symbol in mapping.items():
        rows = raw[raw["Symbol"].eq(symbol)]
        if rows.empty:
            raise ValueError(f"ETF index source has no rows for symbol {symbol}")
        values = pd.Series(pd.to_numeric(rows[value_column], errors="coerce").to_numpy(),
                           index=pd.to_datetime(rows["Date"]).dt.normalize())
        if values.index.duplicated().any():
            raise ValueError(f"ETF index source has duplicate dates for symbol {symbol}")
        if ((values <= 0) & values.notna()).any():
            raise ValueError(f"ETF index source has non-positive values for symbol {symbol}")
        aligned = values.sort_index().reindex(index)
        columns[name] = aligned
        observed = aligned.dropna()
        sources[name] = {
            "source": str(path), "symbol": symbol, "value_column": value_column,
            "kind": "price index as published with the ETF quote; dividends not included",
            "first_value_date": observed.index.min().date().isoformat() if not observed.empty else None,
            "missing_cache_dates_after_first_value": int(aligned.loc[observed.index.min():].isna().sum())
            if not observed.empty else None,
        }
    return pd.DataFrame(columns, index=index), sources


def load_cash_dividends(path: Path) -> pd.DataFrame:
    """Cash-dividend rows of the stock-dividend history: isin, share_class, record_date, Amount (KRW per share),
    snapshot (basDt). Amount 0 rows are kept (often a dividend not decided yet at the snapshot)."""
    if not path.exists():
        raise FileNotFoundError(
            f"{path} is missing; run scripts/kr_stocks/update_kr_stock_fundamentals.py --dividends-only first"
        )
    frame = pd.read_parquet(path)
    missing = {"basDt", "isinCd", "scrsItmsKcd", "dvdnBasDt", "stckDvdnRcd", "stckGenrDvdnAmt"}.difference(frame.columns)
    if missing:
        raise ValueError(f"{path} missing required columns: {sorted(missing)}")
    text = {column: frame[column].fillna("").astype(str).str.strip() for column in
            ("basDt", "isinCd", "scrsItmsKcd", "dvdnBasDt", "stckDvdnRcd", "stckGenrDvdnAmt")}
    cash = text["stckDvdnRcd"].isin(CASH_DIVIDEND_KINDS)
    out = pd.DataFrame({
        "isin": text["isinCd"].str.upper(),
        "share_class": text["scrsItmsKcd"],
        "record_date": pd.to_datetime(text["dvdnBasDt"], format="%Y%m%d", errors="coerce"),
        "Amount": pd.to_numeric(text["stckGenrDvdnAmt"], errors="coerce").astype("float64"),
        "snapshot": text["basDt"],
    })
    return out.loc[cash].reset_index(drop=True)


def load_isin_map(path: Path) -> pd.DataFrame:
    if not path.exists():
        raise FileNotFoundError(
            f"{path} is missing; run scripts/kr_stocks/build_kr_stock_raw_cache.py --krx-isin-map-only first"
        )
    frame = pd.read_parquet(path)
    missing = {"isin", "code"}.difference(frame.columns)
    if missing:
        raise ValueError(f"{path} missing required columns: {sorted(missing)}")
    if frame["isin"].duplicated().any():
        raise ValueError(f"{path} has duplicate ISINs")
    return frame


def map_dividend_codes(dividends: pd.DataFrame, isin_map: pd.DataFrame) -> pd.DataFrame:
    """Short code per dividend row: the KRX ISIN list first; for common shares not in it, the ISIN body
    (KR7 + code + check digits; equal to the KRX code for every common share in the list). Preferred shares
    not in the list stay unmapped: their code cannot be derived from the ISIN reliably."""
    lookup = isin_map.drop_duplicates("isin").set_index("isin")["code"].astype(str)
    listed = dividends["isin"].map(lookup)
    body = dividends["isin"].str.extract(r"^KR7([0-9A-Z]{6})[0-9A-Z]{3}$", expand=False)
    direct = body.where(dividends["share_class"].eq(COMMON_SHARE_CLASS))
    return dividends.assign(
        code=listed.fillna(direct).map(lambda value: _normalize_code(value) if isinstance(value, str) else None),
        map_source=np.select([listed.notna(), direct.notna()], ["krx_isin_map", "common_isin"], default="unmapped"),
    )


def ex_dividend_dates(record_dates: pd.Series, calendar: pd.DatetimeIndex) -> pd.Series:
    """Ex-date for each record date (EX_DATE_RULE); NaT when it would fall before the calendar."""
    calendar = pd.DatetimeIndex(calendar).normalize().unique().sort_values()
    out = pd.Series(pd.NaT, index=record_dates.index, dtype="datetime64[ns]")
    valid = record_dates.notna().to_numpy()
    if len(calendar) == 0 or not valid.any():
        return out
    last = record_dates.max()
    extended = calendar
    if last > calendar[-1]:
        extended = calendar.append(pd.bdate_range(calendar[-1] + pd.Timedelta(days=1), last))
    position = extended.searchsorted(pd.DatetimeIndex(record_dates[valid]), side="right") - 2
    found = position >= 0
    values = np.full(len(position), np.datetime64("NaT"), dtype="datetime64[ns]")
    values[found] = extended[position[found]].to_numpy()
    out.loc[valid] = values
    return out


def market_index_frame(
    index_price: pd.DataFrame | None, market_code: pd.DataFrame,
) -> pd.DataFrame:
    """Per stock and row, the KOSPI or KOSDAQ price index (by the last known market_code) for the price check."""
    out = pd.DataFrame(np.nan, index=market_code.index, columns=market_code.columns)
    if index_price is None:
        return out
    codes = market_code.ffill()
    for market, values in DIVIDEND_MARKET_CODES.items():
        if market not in index_price.columns:
            continue
        level = index_price[market].reindex(market_code.index).to_numpy()[:, None]
        out = out.mask(codes.isin(values), np.repeat(level, out.shape[1], axis=1))
    return out


def build_stock_total_return(
    close: pd.DataFrame,
    raw_close: pd.DataFrame,
    dividends: pd.DataFrame,
    index_value: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, object]]:
    """total_return_price from mapped cash dividends (map_dividend_codes output).

    trade_price is the KRX-adjusted close, so each amount is scaled to the adjusted units of the stock's
    previous close row (amount x adjusted / raw close there). The day's ratio is then
    adjusted_t / adjusted_prev + amount / raw_prev, also when a split takes effect on the ex-date.
    Returns the frame, the applied (Symbol, bar) rows with share = amount / raw previous close, and a report.
    """
    rows = dividends.loc[dividends["Amount"].gt(0) & dividends["record_date"].notna()].copy()
    rows["ex_date"] = ex_dividend_dates(rows["record_date"], close.index)
    usable = rows["code"].notna() & rows["ex_date"].notna()
    events = pd.DataFrame({
        "Date": rows.loc[usable, "ex_date"], "Symbol": rows.loc[usable, "code"],
        "Amount": rows.loc[usable, "Amount"].astype("float64"),
    }).reset_index(drop=True)
    mapped = map_distribution_bars(events, close, close.index)
    applied_rows = mapped["unapplied"].isna()
    row_pos = close.index.get_indexer(mapped.loc[applied_rows, "bar"])
    col_pos = close.columns.get_indexer(mapped.loc[applied_rows, "Symbol"])
    raw_previous = raw_close.reindex(index=close.index, columns=close.columns).ffill().shift(1)
    scale = (close.ffill().shift(1) / raw_previous).to_numpy()[row_pos, col_pos]
    missing_raw = ~(np.isfinite(scale) & (scale > 0))
    mapped.loc[applied_rows, "Amount"] = mapped.loc[applied_rows, "Amount"].to_numpy() * np.where(missing_raw, np.nan, scale)
    mapped.loc[mapped.index[applied_rows][missing_raw], "unapplied"] = "missing_raw_close"
    bars = evaluate_distributions(mapped, close, index_value).rename(columns={"yahoo_dates": "ex_dates"})
    bars["status"] = bars["status"].replace({"excluded_contradicted": "applied_unconfirmed"})
    applied = bars.loc[bars["status"].ne("excluded_implausible")]
    amounts = (
        applied.pivot_table(index="bar", columns="Symbol", values="amount", aggfunc="sum")
        .reindex(index=close.index, columns=close.columns).fillna(0.0)
        if not applied.empty else pd.DataFrame(0.0, index=close.index, columns=close.columns)
    )
    total_return = compute_total_return_price(close, amounts)

    unapplied = mapped.loc[mapped["unapplied"].notna()]
    excluded = bars.loc[bars["status"].eq("excluded_implausible")].sort_values("share", ascending=False)
    end = close.index.max() if len(close.index) else None
    zero = dividends["Amount"].eq(0) & dividends["record_date"].notna()
    recent_zero = zero & (dividends["record_date"] >= end - pd.Timedelta(days=ZERO_AMOUNT_RECENT_DAYS)) if end is not None else zero & False
    report = {
        "ex_date_rule": EX_DATE_RULE,
        "price_check_rule": STOCK_PRICE_CHECK_RULE,
        "cash_dividend_rows": int(len(dividends)),
        "positive_amount_rows": int(len(rows)),
        "zero_amount_rows": int(zero.sum()),
        "zero_amount_recent_rows": int(recent_zero.sum()),
        "zero_amount_recent_note": (
            f"amount 0 with a record date within {ZERO_AMOUNT_RECENT_DAYS} days before the cache end or later: "
            "often not decided at the snapshot; refresh the dividend history before relying on the last months"
        ),
        "code_mapping": {str(k): int(v) for k, v in rows["map_source"].value_counts().items()},
        "unmapped_examples": rows.loc[rows["map_source"].eq("unmapped"), ["isin", "record_date", "Amount"]]
        .head(30).astype(str).to_dict("records"),
        "ex_date_before_calendar_rows": int((rows["code"].notna() & rows["ex_date"].isna()).sum()),
        "bar_rules": {str(k): int(v) for k, v in mapped["rule"].value_counts().items()},
        "unapplied": {str(k): int(v) for k, v in unapplied["unapplied"].value_counts().items()},
        "unapplied_events": [
            {"symbol": row.Symbol, "ex_date": row.Date.date().isoformat(), "amount": float(row.Amount),
             "reason": row.unapplied}
            for row in unapplied.loc[~unapplied["unapplied"].isin({"outside_cache_window"})]
            .head(DIVIDEND_REPORT_LIMIT).itertuples()
        ],
        "bars": int(len(bars)),
        "applied_bars": int(len(applied)),
        "status": {str(k): int(v) for k, v in bars["status"].value_counts().items()},
        "excluded_bars": [
            {"symbol": row.Symbol, "bar": row.bar.date().isoformat(), "amount_adjusted": float(row.amount),
             "share_pct": round(float(row.share) * 100, 4), "stock_return_pct": _pct(row.etf_return)}
            for row in excluded.head(DIVIDEND_REPORT_LIMIT).itertuples()
        ],
    }
    return total_return, applied.loc[:, ["Symbol", "bar", "amount", "share", "status"]], report


def _pct(value: object) -> float | None:
    value = float(value)
    return None if np.isnan(value) else round(value * 100, 4)


def market_dividend_yield(
    applied: pd.DataFrame, market_cap: pd.DataFrame, market_code: pd.DataFrame, codes: tuple[float, ...],
) -> pd.Series:
    """Per row, sum(cap_prev x amount / raw previous close) / sum(cap_prev) over stocks whose previous-row
    market_code is in codes (all share classes, full market cap)."""
    share = (
        applied.pivot_table(index="bar", columns="Symbol", values="share", aggfunc="sum")
        .reindex(index=market_cap.index, columns=market_cap.columns).fillna(0.0)
        if not applied.empty else pd.DataFrame(0.0, index=market_cap.index, columns=market_cap.columns)
    )
    previous_cap = market_cap.shift(1)
    weight = previous_cap.where(market_code.shift(1).isin(codes) & previous_cap.gt(0))
    total = weight.sum(axis=1)
    return ((weight * share).sum(axis=1) / total.where(total > 0)).fillna(0.0)


def extend_total_return_index(
    official: pd.Series, price: pd.Series, dividend_yield: pd.Series,
) -> tuple[pd.Series, dict[str, object]]:
    """Official TR values from their first date; earlier rows chained back from that value:
    TR_prev = TR_t / (price_t / price_prev + dividend_yield_t). Rows without a price stay NaN.

    The report compares the same chain run forward from the first official value with the official values.
    """
    first = official.first_valid_index()
    if first is None:
        raise ValueError(f"No official values for {official.name}")
    filled = price.ffill()
    ratio = (filled / filled.shift(1) + dividend_yield.reindex(price.index).fillna(0.0)).to_numpy()
    start = price.index.get_loc(first)
    out = official.where(official.index >= first).astype("float64")
    if start > 0:
        steps = ratio[1:start + 1]
        out.iloc[:start] = float(official.loc[first]) / np.cumprod(steps[::-1])[::-1]
    out = out.where(price.notna() | (out.index >= first))
    info: dict[str, object] = {
        "official_first_date": first.date().isoformat(),
        "backfilled_rows": int(out.iloc[:start].notna().sum()),
        "missing_rows_after_official_start": int(official.loc[first:].isna().sum()),
    }
    later = official.loc[first:].dropna()
    if len(later) > 1:
        chained = float(official.loc[first]) * pd.Series(ratio, index=price.index).loc[first:].iloc[1:].cumprod()
        chained = pd.concat([pd.Series([float(official.loc[first])], index=[first]), chained]).reindex(later.index)
        years = (later.index[-1] - later.index[0]).days / 365.25
        price_on = filled.reindex(later.index)

        def gap(series: pd.Series) -> float:
            return float(np.log(series.iloc[-1] / series.iloc[0]) - np.log(price_on.iloc[-1] / price_on.iloc[0])) / years * 100

        tracking = (np.log(chained / chained.shift(1)) - np.log(later / later.shift(1))).dropna()
        info["overlap"] = {
            "start": later.index[0].date().isoformat(),
            "end": later.index[-1].date().isoformat(),
            "official_minus_price_pct_per_year": round(gap(later), 4),
            "chained_minus_price_pct_per_year": round(gap(chained), 4),
            "daily_log_tracking_error_annualized_pct": round(float(tracking.std() * np.sqrt(250) * 100), 4),
        }
    return out, info


def _parse_total_return_index_columns(raw: str) -> dict[str, tuple[str, str, str]]:
    mapping: dict[str, tuple[str, str, str]] = {}
    for item in [part.strip() for part in str(raw or "").split(",") if part.strip()]:
        name, separator, rest = item.partition("=")
        parts = [value.strip() for value in rest.split(":")]
        name = name.strip().upper()
        if (not separator or not name or name in mapping or len(parts) != 3 or not all(parts)
                or parts[2].upper() not in DIVIDEND_MARKET_CODES):
            raise ValueError(f"Invalid --total-return-index-columns item: {item}")
        mapping[name] = (parts[0].upper(), _normalize_code(parts[1]), parts[2].upper())
    return mapping


def _write_report(
    out_dir: Path,
    *,
    raw_dir: Path,
    close: pd.DataFrame,
    frames: dict[str, pd.DataFrame],
    industry_frequency: str | None,
    industry_labels: pd.DataFrame | None,
    index_sources: dict[str, dict] | None = None,
    close_source: str = "fdr",
    extra: dict[str, object] | None = None,
) -> None:
    report = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "raw_dir": str(raw_dir),
        "close_source": close_source,
        "close_file": CLOSE_SOURCES[close_source][0],
        "market_value_file": CLOSE_SOURCES[close_source][1],
        "out_dir": str(out_dir),
        "rows": int(len(close)),
        "codes": int(len(close.columns)),
        "start": close.index.min().date().isoformat() if not close.empty else None,
        "end": close.index.max().date().isoformat() if not close.empty else None,
        "industry": (
            {
                "frequency": industry_frequency,
                "labels": int(len(industry_labels)),
                "label_file": str(out_dir / "industry_labels.json"),
            }
            if industry_labels is not None
            else None
        ),
        "index_sources": index_sources or {},
        "frames": {
            name: {
                "rows": int(frame.shape[0]),
                "columns": int(frame.shape[1]),
                "non_null": int(frame.notna().sum().sum()),
            }
            for name, frame in frames.items()
        },
    }
    report.update(extra or {})
    (out_dir / "source_cache_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def main() -> int:
    args = parse_args()
    raw_dir = _resolve(args.raw_dir)
    out_dir = _resolve(args.out_dir)
    close_file, marcap_file = CLOSE_SOURCES[args.close_source]
    close_path = raw_dir / close_file
    marcap_path = raw_dir / marcap_file
    if not close_path.exists():
        raise FileNotFoundError(close_path)
    if not marcap_path.exists():
        raise FileNotFoundError(marcap_path)

    total_return_index_columns = _parse_total_return_index_columns(args.total_return_index_columns)
    if total_return_index_columns and not args.include_total_return:
        raise SystemExit("--total-return-index-columns needs --include-total-return")
    if args.include_total_return and args.close_source != "krx":
        raise SystemExit("--include-total-return needs --close-source krx (raw closes come from krx_price_daily)")

    close = _load_close(close_path, args.start, args.end)
    if close.empty or close.shape[1] == 0:
        raise SystemExit(f"No {close_file} data available after date filtering")

    if args.close_source == "krx":
        krx_columns = list(MARCAP_VALUE_COLUMNS.values()) + (["Close"] if args.include_total_return else [])
        marcap = _load_krx_marcap(raw_dir, args.start, args.end, krx_columns)
    else:
        marcap = _load_marcap(marcap_path, args.start, args.end, list(MARCAP_VALUE_COLUMNS.values()))
    allowed_markets = _parse_markets(args.markets)
    if allowed_markets is not None:
        marcap = marcap[marcap["Market"].isin(allowed_markets)].copy()
    marcap = marcap[marcap["Code"].isin(close.columns)].copy()

    frames: dict[str, pd.DataFrame] = {"trade_price": close}
    for output_name, raw_column in MARCAP_VALUE_COLUMNS.items():
        frames[output_name] = _pivot_marcap(
            marcap,
            value_column=raw_column,
            index=close.index,
            columns=close.columns,
        )
    frames["market_code"] = _pivot_market_code(
        marcap,
        index=close.index,
        columns=close.columns,
    )
    frames["price_available"] = close.notna().astype("float64")
    frames["marcap_available"] = frames["market_cap"].notna().astype("float64")
    industry_labels = None
    if args.include_industry:
        industry_path = raw_dir / _industry_file(args.industry_frequency)
        if not industry_path.exists():
            raise FileNotFoundError(industry_path)
        frames["industry_id"], industry_labels = _load_industry(
            industry_path,
            start=args.start,
            end=args.end,
            index=close.index,
            columns=close.columns,
        )

    index_price_path = raw_dir / INDEX_PRICE_FILE
    if index_price_path.exists():
        index_price = _load_index_price(index_price_path, args.start, args.end)
        if not index_price.empty:
            frames["index_price"] = index_price.reindex(index=close.index)
    index_sources = None
    etf_index_columns = _parse_etf_index_columns(args.etf_index_columns)
    if etf_index_columns:
        extra, index_sources = _load_etf_index_columns(
            _resolve(args.etf_index_raw), etf_index_columns, args.etf_index_value_column, close.index)
        existing = frames.get("index_price")
        if existing is not None and set(existing.columns) & set(extra.columns):
            raise ValueError(f"index_price already has columns: {sorted(set(existing.columns) & set(extra.columns))}")
        combined = extra if existing is None else pd.concat([existing, extra], axis=1)
        frames["index_price"] = combined.reindex(columns=sorted(combined.columns))

    report_extra: dict[str, object] = {}
    if args.include_total_return:
        dividends = map_dividend_codes(load_cash_dividends(raw_dir / DIVIDEND_FILE), load_isin_map(raw_dir / ISIN_MAP_FILE))
        raw_close = _pivot_marcap(marcap, value_column="Close", index=close.index, columns=close.columns)
        frames["total_return_price"], applied, dividend_report = build_stock_total_return(
            close, raw_close, dividends, market_index_frame(frames.get("index_price"), frames["market_code"]))
        isin_map_fetched = pd.read_parquet(raw_dir / ISIN_MAP_FILE, columns=["fetched_at"])["fetched_at"]
        report_extra["dividends"] = {
            "source": str(raw_dir / DIVIDEND_FILE),
            "snapshot_dates": sorted(dividends["snapshot"].unique().tolist()),
            "isin_map": str(raw_dir / ISIN_MAP_FILE),
            "isin_map_fetched_at": str(isin_map_fetched.max()) if len(isin_map_fetched) else None,
            **dividend_report,
        }
        if total_return_index_columns:
            index_price = frames.get("index_price")
            if index_price is None:
                raise ValueError("--total-return-index-columns needs index_price (raw index_price.parquet or --etf-index-columns)")
            index_price = index_price.copy()
            infos = {}
            for name, (price_column, symbol, market) in total_return_index_columns.items():
                if name in index_price.columns or price_column not in index_price.columns:
                    raise ValueError(f"index_price must have {price_column} and must not have {name}")
                official, sources = _load_etf_index_columns(
                    _resolve(args.etf_index_raw), {name: symbol}, args.etf_index_value_column, close.index)
                dividend_yield = market_dividend_yield(
                    applied, frames["market_cap"], frames["market_code"], DIVIDEND_MARKET_CODES[market])
                index_price[name], info = extend_total_return_index(official[name], index_price[price_column], dividend_yield)
                infos[name] = {
                    **{key: value for key, value in sources[name].items() if key in {"source", "symbol", "value_column"}},
                    "kind": "total return index published with the ETF quote; earlier dates chained back from it",
                    "price_column": price_column,
                    "backfill_dividend_market": market,
                    "backfill_rule": "TR_prev = TR_t / (price_t / price_prev + cap-weighted market dividend yield_t)",
                    **info,
                }
            frames["index_price"] = index_price.reindex(columns=sorted(index_price.columns))
            report_extra["total_return_index"] = infos

    out_dir.mkdir(parents=True, exist_ok=True)
    for name, frame in frames.items():
        frame.to_parquet(out_dir / f"{name}.parquet")
    if industry_labels is not None:
        label_payload = {
            str(int(row.industry_id)): str(row.industry_name)
            for row in industry_labels.itertuples(index=False)
        }
        (out_dir / "industry_labels.json").write_text(
            json.dumps(label_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    market_warning = pd.DataFrame("NONE", index=close.index, columns=close.columns)
    market_warning.to_parquet(out_dir / "market_warning.parquet")
    market_meta = _build_market_meta(marcap, close.columns)
    market_meta.to_parquet(out_dir / "market_meta.parquet", index=False)
    _write_report(
        out_dir,
        raw_dir=raw_dir,
        close=close,
        frames=frames,
        industry_frequency=args.industry_frequency if args.include_industry else None,
        industry_labels=industry_labels,
        index_sources=index_sources,
        close_source=args.close_source,
        extra=report_extra,
    )

    print(f"Wrote Korean stock source cache to {out_dir}")
    print(f"Rows: {close.shape[0]}")
    print(f"Codes: {close.shape[1]}")
    print(f"Start: {close.index.min().date()}")
    print(f"End: {close.index.max().date()}")
    print("Wrote: trade_price, market_cap, candle_acc_trade_price, candle_acc_trade_volume, market_code")
    print("Wrote: price_available, marcap_available, market_warning, market_meta")
    if "industry_id" in frames:
        print(
            f"Wrote: industry_id, industry_labels.json "
            f"(frequency={args.industry_frequency}, labels={len(industry_labels)})"
        )
    if "index_price" in frames:
        print("Wrote: index_price")
    if "total_return_price" in frames:
        status = report_extra["dividends"]["status"]
        print(f"Wrote: total_return_price (dividend bars by status: {status})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
