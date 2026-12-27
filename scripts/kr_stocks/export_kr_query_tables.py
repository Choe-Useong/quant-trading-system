#!/usr/bin/env python3
"""Export the KR stock cache (kr_stock_daily) as long tables for SQL and query pages.

Reads the cache (plus the latest raw KIND listed-company snapshot, see company_products) and writes
data/kr_stocks/query/ (backtests and live trading do not read the output). Run it after the cache
build; it replaces the whole output folder at the end, so a failed run leaves the previous export
in place.

Tables (parquet):
- stocks: one row per stock code (current name and market).
- industries: KRX industry id and name.
- index_daily: KOSPI / KOSDAQ / KOSPI200 price and total-return indices.
- daily/daily_YYYY.parquet: one row per trading day and stock with a price or market cap.
- fundamentals_annual, fundamentals_quarterly, shares, dividends: one row per filing (dividends:
  per payment) from the event tables the cache build writes (events/), with exact values, DART
  receipt numbers and available_from (first cache trading day the value can be used).
- company_products: KIND listed-company list (KIND industry, main products, listing date, homepage)
  from the latest data/kr_stocks/raw/kind_listing/YYYYMMDD.parquet. It is the state on its collected
  date for companies listed then, so it must not be used as past information (backtests); skipped
  when no snapshot exists.
manifest.json lists the files, row counts, the data end date and the column meanings.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.kr_stocks.build_kr_stock_source_cache import MARKET_CODE_MAP

DEFAULT_CACHE_DIR = ROOT_DIR / "data" / "stocks_cache" / "kr_stock_daily"
DEFAULT_OUT_DIR = ROOT_DIR / "data" / "kr_stocks" / "query"
DEFAULT_KIND_LISTING_DIR = ROOT_DIR / "data" / "kr_stocks" / "raw" / "kind_listing"
MARKET_NAMES = {code: name for name, code in MARKET_CODE_MAP.items()}

# output column -> (cache frame, meaning)
DAILY_COLUMNS = {
    "close": ("trade_price", "종가(원, 분할·병합 수정)"),
    "total_return_close": ("total_return_price", "현금배당 재투자 수정종가(원)"),
    "market_cap": ("market_cap", "시가총액(원)"),
    "outstanding_market_cap": ("fundamental_outstanding_market_cap", "유통주식 기준 시가총액(원)"),
    "trading_value": ("candle_acc_trade_price", "거래대금(원)"),
    "volume": ("candle_acc_trade_volume", "거래량(주)"),
}
DAILY_FLAGS = {
    "common_share": ("common_share_flag", "보통주 여부"),
    "financial_sector": ("financial_sector_flag", "금융·리츠 여부(그날 KRX 업종 기준)"),
}
EVENT_TABLE_DIR = "events"  # written by build_kr_stock_fundamental_cache.py
REPORT_TYPES = {"11013": "1분기", "11012": "반기", "11014": "3분기", "11011": "사업보고서"}
# output column -> (event-table column, kind, meaning). kind: str, date, yyyymmdd, int, float,
# bool, report_type, available (first trading day on or after the activation date).
AVAILABLE = ("activation_date", "available", "이 값을 쓸 수 있는 첫 거래일(캐시 기준, 데이터 끝 이후면 비어 있음)")
STOCK = ("stock_code", "str", "종목코드 6자리")
USED = ("used_in_cache", "bool", "캐시(백테스트)가 쓰는 공시인지. 이미 더 최근 결산기가 반영된 뒤의 옛 결산기 정정은 아님")
ANNUAL_COLUMNS = {
    "stock_code": STOCK,
    "rcept_no": ("rcept_no", "str", "DART 접수번호"),
    "report_name": ("report_nm", "str", "보고서명([기재정정] 등 포함)"),
    "is_final": ("is_final", "bool", "그 사업연도의 마지막(최신) 공시인지"),
    "filing_date": ("report_date", "date", "공시 접수일"),
    "available_from": AVAILABLE,
    "fiscal_year": ("fundamental_financial_year", "int", "사업연도"),
    "period_end": ("basDt", "yyyymmdd", "결산일"),
    "statement": ("fnclDcd", "str", "110 연결, 120 별도"),
    "currency": ("curCd", "str", "보고 통화(원화가 아니면 금액 결측)"),
    "revenue": ("fundamental_revenue", "float", "매출(원)"),
    "operating_profit": ("fundamental_operating_profit", "float", "영업이익(원)"),
    "net_income": ("fundamental_net_income", "float", "순이익(원, 연결은 소수주주 몫 포함)"),
    "owners_net_income": (
        "fundamental_fact_owners_net_income", "float", "지배주주 순이익(원, 캐시 빌드에 --fact-items로 넣었을 때만)"
    ),
    "pretax_income": ("fundamental_pretax_income", "float", "법인세차감전순이익(원)"),
    "total_assets": ("fundamental_total_assets", "float", "자산(원)"),
    "total_liabilities": ("fundamental_total_liabilities", "float", "부채(원)"),
    "total_equity": ("fundamental_total_equity", "float", "자본(원)"),
    "owners_equity": ("fundamental_fact_owners_equity", "float", "기말 지배기업 소유주 귀속 자본(원, 미수집 시 결측)"),
    "beginning_total_equity": (
        "fundamental_beginning_total_equity", "float", "기초자본(원, 이 공시 때 알려진 직전 사업연도 자본)"
    ),
    "capital_stock": ("fundamental_capital_stock", "float", "자본금(원)"),
    "roe": ("fundamental_roe", "float", "순이익 / 기말 자본"),
    "roa": ("fundamental_roa", "float", "순이익 / 자산"),
    "operating_margin": ("fundamental_operating_margin", "float", "영업이익 / 매출"),
    "net_margin": ("fundamental_net_margin", "float", "순이익 / 매출"),
    "debt_to_equity": ("fundamental_debt_to_equity", "float", "부채 / 자본"),
    "used_in_cache": USED,
}
QUARTERLY_COLUMNS = {
    "stock_code": STOCK,
    "rcept_no": ("rcept_no", "str", "DART 접수번호"),
    "report_type": ("reprt_code", "report_type", "1분기, 반기, 3분기, 사업보고서"),
    "filing_date": ("activation_date", "filing", "공시 접수일(목록 접수일과 접수번호 날짜 중 늦은 날)"),
    "available_from": AVAILABLE,
    "period_end": ("period_end", "date", "결산일(분기말)"),
    "statement": ("statement", "str", "110 연결, 120 별도"),
    "q_revenue": ("fundamental_q_revenue", "float", "분기 매출(원, 3개월)"),
    "q_operating_profit": ("fundamental_q_operating_profit", "float", "분기 영업이익(원)"),
    "q_net_income": ("fundamental_q_net_income", "float", "분기 순이익(원, 연결은 소수주주 몫 포함)"),
    "q_revenue_yoy": ("fundamental_q_revenue_yoy", "float", "분기 매출 전년 동기 대비 변화율"),
    "q_operating_profit_yoy": ("fundamental_q_operating_profit_yoy", "float", "분기 영업이익 전년 동기 대비 변화율"),
    "q_net_income_yoy": ("fundamental_q_net_income_yoy", "float", "분기 순이익 전년 동기 대비 변화율"),
    "ttm_revenue": ("fundamental_ttm_revenue", "float", "최근 4분기 매출(원)"),
    "ttm_operating_profit": ("fundamental_ttm_operating_profit", "float", "최근 4분기 영업이익(원)"),
    "ttm_net_income": ("fundamental_ttm_net_income", "float", "최근 4분기 순이익(원)"),
    "q_owners_net_income": (
        "fundamental_fact_q_owners_net_income", "float", "분기 지배주주 순이익(원, 3개월, 캐시 빌드에 --fact-items로 넣었을 때만)"
    ),
    "ttm_owners_net_income": (
        "fundamental_fact_ttm_owners_net_income", "float", "최근 4분기 지배주주 순이익(원, --fact-items로 넣었을 때만)"
    ),
    "ttm_roe": ("fundamental_ttm_roe", "float", "TTM 순이익 / 기말 자본"),
    "ttm_operating_margin": ("fundamental_ttm_operating_margin", "float", "TTM 영업이익 / TTM 매출"),
    "total_assets": ("fundamental_q_total_assets", "float", "분기말 자산(원)"),
    "total_liabilities": ("fundamental_q_total_liabilities", "float", "분기말 부채(원)"),
    "total_equity": ("fundamental_q_total_equity", "float", "분기말 자본(원)"),
    "owners_equity": ("fundamental_fact_q_owners_equity", "float", "분기말 지배기업 소유주 귀속 자본(원, 미수집 시 결측)"),
    "used_in_cache": USED,
}
SHARE_COLUMNS = {
    "stock_code": STOCK,
    "rcept_no": ("rcptNo", "str", "DART 접수번호(주식 총수 현황이 실린 정기보고서)"),
    "fiscal_year": ("bizYear", "int", "사업연도"),
    "as_of": ("statement_date", "date", "주식 수 기준일"),
    "filing_date": ("report_date", "date", "공시 접수일"),
    "available_from": AVAILABLE,
    "issued_shares": ("fundamental_issued_shares", "float", "발행주식수(보통주)"),
    "treasury_shares": ("fundamental_treasury_shares", "float", "자기주식수(확인 안 되면 결측)"),
    "outstanding_shares": ("fundamental_outstanding_shares", "float", "유통주식수 = 발행 - 자기주식(최대주주 지분 포함)"),
    "treasury_share_ratio": ("fundamental_treasury_share_ratio", "float", "자기주식 / 발행"),
    "outstanding_share_ratio": ("fundamental_outstanding_share_ratio", "float", "유통 / 발행"),
}
# The cache only uses these when the filing's outstanding-share check passed.
SHARE_CHECKED_COLUMNS = ("treasury_shares", "outstanding_shares", "treasury_share_ratio", "outstanding_share_ratio")
DIVIDEND_COLUMNS = {
    "stock_code": STOCK,
    "record_date": ("record_date", "date", "배당기준일"),
    "payment_date": ("payment_date", "date", "현금배당 지급일"),
    "available_from": (
        "activation_date", "available",
        "지급일 다음 날 이후 첫 거래일(캐시 시작 전 지급은 캐시 첫날, 지급일이 없거나 데이터 끝 이후면 비어 있음)",
    ),
    "dividend_per_share": ("fundamental_cash_dividend_per_share", "float", "보통주 1주당 현금배당(원)"),
    "record_share_count": ("record_share_count", "float", "배당기준일 발행주식수"),
    "cash_dividend_amount": (
        "fundamental_cash_dividend_amount_proxy", "float", "현금배당 총액 추정(원) = 주당배당 x 기준일 발행주식수"
    ),
}
# written by build_kr_stock_raw_cache.py --kind-listing-only / --include-kind-listing
COMPANY_PRODUCT_COLUMNS = {
    "stock_code": "종목코드 6자리(KIND, 영문 포함 코드 그대로)",
    "company_name": "회사명(KIND)",
    "kind_market": "KIND 시장구분(유가, 코스닥, 코넥스)",
    "kind_industry": "KIND 업종(KRX 업종 id와 다른 분류)",
    "main_products": "주요제품(KIND)",
    "listing_date": "상장일",
    "homepage": "홈페이지",
    "collected_date": "수집일(KST). 이 날 상장 중인 회사의 그날 기준 정보이며 과거 시점 값이 아님",
}
FILING_TABLES = {
    "fundamentals_annual": ("annual", ANNUAL_COLUMNS),
    "fundamentals_quarterly": ("quarterly", QUARTERLY_COLUMNS),
    "shares": ("shares", SHARE_COLUMNS),
    "dividends": ("dividends", DIVIDEND_COLUMNS),
}
KEY_MEANINGS = {
    "date": "거래일",
    "stock_code": "종목코드 6자리",
    "name": "종목명(마지막으로 확인된 이름)",
    "market": "그날 시장(KOSPI, KOSDAQ, KOSDAQ GLOBAL)",
    "industry_id": "그날 KRX 업종 id(그날까지의 마지막 월별 스냅샷)",
    "industry_name": "업종 이름(현재 이름)",
}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR), help="kr_stock_daily cache folder.")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="Output folder (replaced as a whole).")
    parser.add_argument(
        "--kind-listing-dir", default=str(DEFAULT_KIND_LISTING_DIR),
        help="KIND listed-company snapshots (YYYYMMDD.parquet); the latest one becomes company_products.",
    )
    return parser.parse_args(argv)


def _frame(cache_dir: Path, name: str, index: pd.Index, columns: pd.Index) -> np.ndarray:
    path = cache_dir / f"{name}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"Cache frame not found: {path}")
    frame = pd.read_parquet(path)
    if not (frame.index.equals(index) and frame.columns.equals(columns)):
        frame = frame.reindex(index=index, columns=columns)
    return frame.to_numpy(dtype="float64")


def _dates(values: np.ndarray) -> pa.Array:
    return pa.array(np.asarray(values, dtype="datetime64[D]"), type=pa.date32())


def _write(table: pa.Table, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path, compression="zstd")
    return table.num_rows


def export_company_products(kind_dir: Path, path: Path) -> tuple[int, str] | None:
    """Latest KIND snapshot -> company_products.parquet. None when there is no snapshot."""
    snapshots = sorted(kind_dir.glob("[0-9]" * 8 + ".parquet")) if kind_dir.is_dir() else []
    if not snapshots:
        return None
    frame = pd.read_parquet(snapshots[-1], columns=list(COMPANY_PRODUCT_COLUMNS))
    table = pa.table({
        **{name: pa.array(frame[name], type=pa.string(), from_pandas=True)
           for name in COMPANY_PRODUCT_COLUMNS if name not in ("listing_date", "collected_date")},
        "listing_date": _dates(frame["listing_date"].to_numpy()),
        "collected_date": _dates(frame["collected_date"].to_numpy()),
    }).select(list(COMPANY_PRODUCT_COLUMNS))
    return _write(table, path), snapshots[-1].name


def _labels(cache_dir: Path) -> dict[int, str]:
    path = cache_dir / "industry_labels.json"
    if not path.exists():
        return {}
    return {int(key): str(value) for key, value in json.loads(path.read_text(encoding="utf-8")).items()}


def export_daily(cache_dir: Path, out_dir: Path, index: pd.DatetimeIndex, columns: pd.Index,
                 names: pd.Series, industry_names: dict[int, str]) -> dict[str, int]:
    values = {out: _frame(cache_dir, frame, index, columns) for out, (frame, _) in DAILY_COLUMNS.items()}
    flags = {out: _frame(cache_dir, frame, index, columns) for out, (frame, _) in DAILY_FLAGS.items()}
    market = _frame(cache_dir, "market_code", index, columns)
    # Filled only on snapshot days in the cache; the cache's users carry the last snapshot forward.
    industry = pd.DataFrame(_frame(cache_dir, "industry_id", index, columns)).ffill().to_numpy()
    keep = ~(np.isnan(values["close"]) & np.isnan(values["market_cap"]))
    code_names = names.reindex(columns).to_numpy(dtype=object)
    rows_by_year: dict[str, int] = {}
    years = index.year.to_numpy()
    for year in np.unique(years):
        rows, cols = np.nonzero(keep & (years == year)[:, None])
        industry_ids = industry[rows, cols]
        data = {
            "date": _dates(index.to_numpy()[rows]),
            "stock_code": pa.array(columns.to_numpy()[cols]).dictionary_encode(),
            "name": pa.array(code_names[cols], type=pa.string()).dictionary_encode(),
            "market": pa.array(pd.Series(market[rows, cols]).map(MARKET_NAMES), type=pa.string()).dictionary_encode(),
            "industry_id": pa.array(industry_ids, type=pa.float64(), from_pandas=True).cast(pa.int16()),
            "industry_name": pa.array(
                pd.Series(industry_ids).map(lambda value: None if np.isnan(value) else industry_names.get(int(value))),
                type=pa.string(),
            ).dictionary_encode(),
        }
        for out in DAILY_COLUMNS:
            data[out] = pa.array(values[out][rows, cols], from_pandas=True)
        for out in DAILY_FLAGS:
            flag = flags[out][rows, cols]
            data[out] = pa.array(np.where(np.isnan(flag), None, flag == 1.0), type=pa.bool_())
        rows_by_year[str(year)] = _write(pa.table(data), out_dir / "daily" / f"daily_{year}.parquet")
    return rows_by_year


def _first_trading_days(dates: pd.Series, index: pd.DatetimeIndex) -> pa.Array:
    """First cache trading day on or after each date (the frames' forward-fill rule)."""
    values = pd.to_datetime(dates).to_numpy("datetime64[ns]")
    positions = index.searchsorted(values, side="left")
    inside = (positions < len(index)) & ~np.isnat(values)
    out = np.full(len(values), np.datetime64("NaT"), dtype="datetime64[ns]")
    out[inside] = index.to_numpy()[positions[inside]]
    return pa.array(out.astype("datetime64[D]"), type=pa.date32(), from_pandas=True)


def _date_column(values: pd.Series) -> pa.Array:
    dates = pd.to_datetime(values, errors="coerce").to_numpy("datetime64[ns]")
    return pa.array(dates.astype("datetime64[D]"), type=pa.date32(), from_pandas=True)


def _convert(values: pd.Series, kind: str, index: pd.DatetimeIndex) -> pa.Array:
    if kind == "available":
        return _first_trading_days(values, index)
    if kind == "filing":
        return _date_column(pd.to_datetime(values) - pd.Timedelta(days=1))
    if kind == "date":
        return _date_column(values)
    if kind == "yyyymmdd":
        return _date_column(pd.to_datetime(values.astype(str).str.replace(r"\D", "", regex=True),
                                           format="%Y%m%d", errors="coerce"))
    if kind == "int":
        return pa.array(pd.to_numeric(values, errors="coerce").to_numpy("float64"), from_pandas=True).cast(pa.int16())
    if kind == "float":
        return pa.array(pd.to_numeric(values, errors="coerce").to_numpy("float64"), from_pandas=True)
    if kind == "bool":
        return pa.array(values.map(lambda value: None if pd.isna(value) else bool(value)), type=pa.bool_())
    if kind == "report_type":
        return pa.array(values.astype(str).map(REPORT_TYPES), type=pa.string())
    return pa.array(values.map(lambda value: None if pd.isna(value) else str(value)), type=pa.string())


def export_filing_table(cache_dir: Path, out_path: Path, source: str, spec: dict[str, tuple[str, str, str]],
                        index: pd.DatetimeIndex) -> int:
    """One row per filing (dividends: per payment) from the build's event table, exact values."""
    path = cache_dir / EVENT_TABLE_DIR / f"{source}.parquet"
    if not path.exists():
        raise FileNotFoundError(
            f"Event table not found: {path}. Rebuild the cache with build_kr_stock_fundamental_cache.py "
            "(the matching --include-* option writes it)."
        )
    events = pd.read_parquet(path)
    sort_columns = [column for column in ("stock_code", "activation_date", "rcept_no", "rcptNo") if column in events]
    events = events.sort_values(sort_columns, kind="mergesort").reset_index(drop=True)
    if source == "shares" and "fundamental_outstanding_share_available" in events:
        checked = events["fundamental_outstanding_share_available"].eq(1.0)
        for out in SHARE_CHECKED_COLUMNS:
            column = spec[out][0]
            if column in events:
                events[column] = events[column].where(checked)
    # Columns the build did not write in this run (e.g. versions without --use-xbrl-versions) stay empty.
    missing = pd.Series(np.nan, index=events.index, dtype="float64")
    data = {
        out: _convert(events.get(column, missing), kind, index)
        for out, (column, kind, _) in spec.items()
    }
    return _write(pa.table(data), out_path)


def _publish(work_dir: Path, out_dir: Path, old_dir: Path) -> None:
    """Swap the new output in; on failure the previous output is put back."""
    if old_dir.exists():
        shutil.rmtree(old_dir)
    if out_dir.exists():
        out_dir.rename(old_dir)
    try:
        work_dir.rename(out_dir)
    except OSError:
        if old_dir.exists() and not out_dir.exists():
            old_dir.rename(out_dir)
        raise
    # A leftover .old (e.g. a file held open) is removed by the next run.
    shutil.rmtree(old_dir, ignore_errors=True)


def _meanings(spec: dict[str, tuple]) -> dict[str, str]:
    return {out: values[-1] for out, values in spec.items()}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cache_dir = Path(args.cache_dir)
    out_dir = Path(args.out_dir)
    work_dir = out_dir.with_name(out_dir.name + ".tmp")
    old_dir = out_dir.with_name(out_dir.name + ".old")
    # A run that stopped between the two renames below left only the previous output in .old.
    if old_dir.exists() and not out_dir.exists():
        old_dir.rename(out_dir)
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)

    reference = pd.read_parquet(cache_dir / "trade_price.parquet")
    index, columns = pd.DatetimeIndex(reference.index), reference.columns
    del reference
    # available_from uses the calendar the fundamentals build used (it can be cut with --start/--end).
    fundamental_index = pd.DatetimeIndex(pd.read_parquet(cache_dir / "fundamental_available.parquet").index)
    meta = pd.read_parquet(cache_dir / "market_meta.parquet")
    names = meta.set_index("market")["korean_name"]
    industry_names = _labels(cache_dir)

    tables: dict[str, dict[str, object]] = {}
    stocks = pa.table({
        "stock_code": pa.array(meta["market"].astype(str)),
        "name": pa.array(meta["korean_name"].astype(str)),
        "market": pa.array(meta["english_name"].astype(str)),
    })
    tables["stocks"] = {
        "files": ["stocks.parquet"], "rows": _write(stocks, work_dir / "stocks.parquet"),
        "columns": {"stock_code": KEY_MEANINGS["stock_code"], "name": KEY_MEANINGS["name"],
                    "market": "마지막으로 확인된 시장"},
    }
    industries = pa.table({
        "industry_id": pa.array(list(industry_names), type=pa.int16()),
        "industry_name": pa.array(list(industry_names.values()), type=pa.string()),
    })
    tables["industries"] = {
        "files": ["industries.parquet"], "rows": _write(industries, work_dir / "industries.parquet"),
        "columns": {"industry_id": KEY_MEANINGS["industry_id"], "industry_name": KEY_MEANINGS["industry_name"]},
    }
    index_price = pd.read_parquet(cache_dir / "index_price.parquet")
    index_table = pa.table({"date": _dates(index_price.index.to_numpy()),
                            **{str(name): pa.array(index_price[name].to_numpy(), from_pandas=True)
                               for name in index_price.columns}})
    tables["index_daily"] = {
        "files": ["index_daily.parquet"], "rows": _write(index_table, work_dir / "index_daily.parquet"),
        "columns": {"date": KEY_MEANINGS["date"], **{str(name): f"{name} 지수" for name in index_price.columns}},
    }

    daily_rows = export_daily(cache_dir, work_dir, index, columns, names, industry_names)
    tables["daily"] = {
        "files": [f"daily/daily_{year}.parquet" for year in daily_rows],
        "rows": sum(daily_rows.values()),
        "rows_by_year": daily_rows,
        "columns": {
            **{key: KEY_MEANINGS[key] for key in ("date", "stock_code", "name", "market", "industry_id", "industry_name")},
            **_meanings(DAILY_COLUMNS), **_meanings(DAILY_FLAGS),
        },
    }
    for name, (source, spec) in FILING_TABLES.items():
        rows = export_filing_table(cache_dir, work_dir / f"{name}.parquet", source, spec, fundamental_index)
        tables[name] = {"files": [f"{name}.parquet"], "rows": rows, "columns": _meanings(spec)}

    products = export_company_products(Path(args.kind_listing_dir), work_dir / "company_products.parquet")
    if products is None:
        print(f"company_products: skipped (no KIND snapshot in {args.kind_listing_dir})")
    else:
        tables["company_products"] = {
            "files": ["company_products.parquet"], "rows": products[0], "source_snapshot": products[1],
            "columns": dict(COMPANY_PRODUCT_COLUMNS),
        }

    cache_report_path = cache_dir / "fundamental_cache_report.json"
    cache_report = json.loads(cache_report_path.read_text(encoding="utf-8")) if cache_report_path.exists() else {}
    manifest = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "cache_dir": str(cache_dir),
        "data_start": str(index.min().date()),
        "data_end": str(index.max().date()),
        "fundamental_cache_built_at": cache_report.get("created_at"),
        "notes": [
            "금액 단위는 원. 외화로 보고한 금액은 결측(DATA-029), 비율은 유지.",
            (
                "재무·주식 수·배당 표는 공시(배당은 지급) 1건이 1줄이고, 금액은 원값 그대로다. 연간 재무와 주식 수는"
                " 같은 종목이 같은 날 여러 건을 내면 마지막 1건만 있다(캐시와 같음)."
            ),
            (
                "어느 날 기준 재무 값: used_in_cache가 참이고 available_from이 그 날짜 이하인 줄 중 available_from이"
                " 가장 늦은 줄(같으면 period_end, 그다음 rcept_no가 가장 늦은 줄). 백테스트가 쓰는 값과 같다."
                " 옛 결산기의 늦은 정정은 최신 결산기를 덮지 않는다. available_from이 비면 데이터 끝 이후 공시다."
            ),
            "종목명·업종 이름은 현재 이름이다. 업종 구성(industry_id)은 그날 기준이다.",
            (
                "company_products(KIND 주요제품·업종)는 collected_date에 상장 중인 회사의 그날 기준 정보다. 상장폐지 회사가"
                " 없고 과거 시점 값이 아니므로 과거 날짜의 비교·선정에 쓰면 미래 정보가 들어간다."
            ),
        ],
        "tables": tables,
    }
    (work_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    _publish(work_dir, out_dir, old_dir)
    for name, info in tables.items():
        print(f"{name}: rows={info['rows']}")
    print(f"saved: {out_dir} (data_end={manifest['data_end']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
