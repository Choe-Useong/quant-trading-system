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

from scripts.kr_stocks.dart_bulk_financials import (  # noqa: E402
    EQUITY_SPLIT_SHEETS,
    FACT_COLUMN_PREFIX,
    OWNERS_EQUITY_TAG,
    OWNERS_NET_INCOME_TAG,
    attach_annual_facts,
    fact_tags_needed,
    load_annual_calc_pairs,
    load_annual_facts,
    load_annual_split_rows,
    load_annual_xbrl_rows,
    load_total_rows,
    parse_fact_items,
)
from scripts.kr_stocks.dart_share_counts import SHARE_COUNT_FILE, merge_dart_sources  # noqa: E402
from scripts.kr_stocks.dart_xbrl import (
    XBRL_ITEM_COLUMNS,
    annual_filing_versions,
    extract_period_ym,
    filing_unit_factor,
    multi_period_year_periods,
    unit_scale_comparable,
    unit_scale_factors,
)
from scripts.kr_stocks.quarterly_fundamentals import (
    FLOAT64_FRAMES,
    QUARTERLY_FRAMES,
    annual_report_rows,
    build_quarterly_events,
)

DEFAULT_RAW_DIR = ROOT / "data" / "kr_stocks" / "raw"
DEFAULT_SOURCE_CACHE_DIR = ROOT / "data" / "stocks_cache" / "kr_stock_daily"

CORP_MAP_FILE = "fundamental_corp_map.parquet"
DISCLOSURE_FILE = "fundamental_disclosures.parquet"
SUMMARY_FILE = "fundamental_summary.parquet"
STOCK_ISSUANCE_FILE = "fundamental_stock_issuance_disclosures.parquet"
STOCK_DIVIDEND_FILE = "fundamental_stock_dividends.parquet"
XBRL_VALUES_FILE = "fundamental_xbrl_values.parquet"
QUARTERLY_VALUES_FILE = "fundamental_quarterly_values.parquet"
FACTS_DIR = "fundamental_facts"
MARCAP_FILE = "marcap_daily.parquet"
REPORT_FILE = "fundamental_cache_report.json"
DOWNLOAD_REPORT_FILE = "fundamental_download_report.json"
# Download times of each raw source (update_kr_stock_fundamentals.py). The summary,
# stock-issuance and dividend sources only give the latest filing's values, and the
# disclosure list decides which filing is the latest at each date (DATA-028). A summary
# newer than the list dates a later correction back to the original's date; a source older
# than the list has no values for corrections the list knows. Stock-issuance, dividend and
# XBRL sources newer than the list only leave values missing, so they may be downloaded later.
SOURCE_REFRESH_KEY = "source_refreshed_at"
SOURCE_TIME_TOLERANCE = pd.Timedelta(days=1)

RAW_VALUE_COLUMNS = {
    "fundamental_revenue": "enpSaleAmt",
    "fundamental_operating_profit": "enpBzopPft",
    "fundamental_net_income": "enpCrtmNpf",
    "fundamental_pretax_income": "iclsPalClcAmt",
    "fundamental_total_assets": "enpTastAmt",
    "fundamental_total_liabilities": "enpTdbtAmt",
    "fundamental_total_equity": "enpTcptAmt",
    "fundamental_capital_stock": "enpCptlAmt",
}

# The data.go.kr summary reports some missing items as 0 (e.g. Hyundai Motor
# consolidated net income FY2018-2022). An exact 0 is treated as missing for
# items that cannot plausibly be exactly 0 for a listed company. Revenue is
# excluded because pre-revenue companies do report 0.
ZERO_AS_MISSING_COLUMNS = frozenset(
    {
        "fundamental_operating_profit",
        "fundamental_net_income",
        "fundamental_pretax_income",
        "fundamental_total_assets",
        "fundamental_total_liabilities",
        "fundamental_total_equity",
        "fundamental_capital_stock",
    }
)

# A fiscal period that ends fewer days after the previous annual-report period is not a
# full year (same lower bound as the XBRL annual-duration check). DATA-024/025.
SUB_ANNUAL_PERIOD_DAYS = 350
FLOW_VALUE_COLUMNS = (
    "fundamental_revenue",
    "fundamental_operating_profit",
    "fundamental_net_income",
    "fundamental_pretax_income",
)

# financial_sector_flag: KRX industry labels (point-in-time industry_id frame).
FINANCIAL_SECTOR_FLAG_FILE = "financial_sector_flag.parquet"
FINANCIAL_INDUSTRIES = frozenset({"은행", "보험", "증권"})
OTHER_FINANCE_INDUSTRIES = frozenset({"기타금융", "금융"})  # KOSPI / KOSDAQ label
# KSIC 64992 covers financial and non-financial holding companies alike; only a
# financial holding company may use "금융지주" in its name (금융지주회사법 제5조의3).
HOLDING_COMPANY_KSIC = "64992"
FINANCIAL_HOLDING_NAME = "금융지주"
# A REIT must carry "부동산투자회사" in its name (부동산투자회사법).
REIT_NAME = "부동산투자회사"
# KRX labelled many KOSPI holding companies 기타금융 (most in 2017-07..2019-05: SK이노베이션, 두산밥캣,
# 대웅...). On KOSPI dates an other-finance label counts only if the OpenDART industry code is financial
# (KSIC 64-66). KOSDAQ keeps the label: a SPAC's later merger gives it an operating code, which would
# reclassify its SPAC years with hindsight (DATA-046).
FINANCIAL_KSIC_PREFIXES = ("64", "65", "66")
KOSPI_MARKET_CODE = 1.0
# OpenDART cuts some codes to "649", which also covers venture capital and SPACs. These 649 companies
# were read in an annual report as non-financial holding companies (receipt numbers; DATA-046).
CHECKED_NON_FINANCIAL_649 = {
    "001230": "20260318000823",  # 동국홀딩스: 철강 자회사 지주
    "001800": "20260318000838",  # 오리온홀딩스: 식품 자회사 지주
    "004800": "20260312000976",  # 효성: 정보통신·펌프·수입차 등, 섬유·중공업 자회사
    "012320": "20260323001615",  # 경동인베스트: 플랜트·물류·발전 자회사
    "012630": "20250318001151",  # HDC: 건설·부동산 자회사 지주
    "034810": "20260323001389",  # 해성산업: 제지·산업용품·반도체부품 자회사
    "107590": "20260319001135",  # 미원홀딩스: 화학 자회사 지주, 상품매출·창고
    "192400": "20210322000722",  # 쿠쿠홀딩스: 가전(쿠쿠전자) 자회사 지주
    "900310": "20260422000692",  # 컬러레이홀딩스: 진주광택안료 제조
}

# Amounts of statements not reported in KRW (summary curCd) are left missing (DATA-029);
# ratios of two amounts in the same currency are kept. A missing curCd counts as KRW.
REPORTING_CURRENCY = "KRW"

DERIVED_ABSOLUTE_EVENT_COLUMNS = [
    "fundamental_beginning_total_equity",
]

DEFAULT_EVENT_COLUMNS = [
    "fundamental_operating_margin",
    "fundamental_net_margin",
    "fundamental_roe",
    "fundamental_roa",
    "fundamental_debt_to_equity",
    "fundamental_available",
    "fundamental_statement_type",
    "fundamental_financial_year",
]

STOCK_ISSUANCE_EVENT_COLUMNS = {
    "fundamental_issued_shares": "float64",
    "fundamental_treasury_shares": "float64",
    "fundamental_outstanding_shares": "float64",
    "fundamental_treasury_share_ratio": "float32",
    "fundamental_outstanding_share_ratio": "float32",
    "fundamental_stock_issuance_available": "float32",
    "fundamental_outstanding_share_available": "float32",
}

DIVIDEND_TTM_MONTHS = 12

# Filing-level event tables (one row per filing / payment, exact float64 values) written next to
# the frames, for lookups and query pages. The frames are built from the same events.
EVENT_TABLE_DIR = "events"
EVENT_TABLE_COLUMNS = {
    "annual": [
        "stock_code", "corp_code", "rcept_no", "report_nm", "version", "is_final", "report_date",
        "activation_date", "fundamental_financial_year", "basDt", "fnclDcd", "curCd",
        *RAW_VALUE_COLUMNS, "fundamental_beginning_total_equity", *DEFAULT_EVENT_COLUMNS[:5],
    ],
    "quarterly": ["stock_code", "rcept_no", "reprt_code", "statement", "activation_date", "period_end"],
    "shares": [
        "stock_code", "rcptNo", "bizYear", "statement_date", "report_date", "activation_date",
        *(column for column in STOCK_ISSUANCE_EVENT_COLUMNS if column != "fundamental_stock_issuance_available"),
    ],
    "dividends": [
        "stock_code", "record_date", "payment_date", "activation_date", "fundamental_cash_dividend_per_share",
        "record_share_count", "fundamental_cash_dividend_amount_proxy",
    ],
}


# Facts of every report for the quarterly fact frames (the annual report is the fourth quarter).
QUARTERLY_FACT_REPORTS = ("Q1", "H1", "Q3", "FY")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Build point-in-time Korean-stock fundamental wide frames. "
            "Final filing values become available from the next trading day."
        )
    )
    parser.add_argument("--raw-dir", default=str(DEFAULT_RAW_DIR))
    parser.add_argument("--source-cache-dir", default=str(DEFAULT_SOURCE_CACHE_DIR))
    parser.add_argument(
        "--out-dir",
        default="",
        help="Output directory. Defaults to --source-cache-dir.",
    )
    parser.add_argument("--start", default="")
    parser.add_argument("--end", default="")
    parser.add_argument(
        "--include-absolute",
        action="store_true",
        help="Also write absolute financial-statement value frames.",
    )
    parser.add_argument(
        "--include-stock-issuance",
        action="store_true",
        help=(
            "Build point-in-time issued, treasury, and outstanding-share frames "
            "from stock-issuance disclosures."
        ),
    )
    parser.add_argument(
        "--include-dart-share-counts",
        action="store_true",
        help=(
            "With --include-stock-issuance: add the DART share counts of periodic reports "
            f"({SHARE_COUNT_FILE}, update_kr_stock_fundamentals.py --share-counts-only) to the "
            "data.go.kr rows (receipts data.go.kr has with counts keep its rows), and let a total row "
            "equal to the listed common shares stand for the common row."
        ),
    )
    parser.add_argument(
        "--include-dividends",
        action="store_true",
        help=(
            "Build point-in-time trailing cash-dividend amount proxy frames. "
            "Payments become available on the day after the cash payment date."
        ),
    )
    parser.add_argument(
        "--include-financial-sector-flag",
        action="store_true",
        help=(
            f"Also write {FINANCIAL_SECTOR_FLAG_FILE} (1 = bank, insurer, securities, other "
            "finance except non-financial holding companies, or REIT). Needs industry_id "
            "and industry_labels.json in --source-cache-dir and induty_code in the corp map."
        ),
    )
    parser.add_argument(
        "--use-xbrl-versions",
        action="store_true",
        help=(
            "Activate every annual filing version: earlier filings of a "
            "corrected period use their own XBRL values from "
            f"{XBRL_VALUES_FILE} (update_kr_stock_fundamentals.py "
            "--include-xbrl-versions). Without it only the final filing is used."
        ),
    )
    parser.add_argument(
        "--include-quarterly",
        action="store_true",
        help=(
            "Also write quarterly frames (fundamental_q_*, fundamental_ttm_*) from "
            f"{QUARTERLY_VALUES_FILE} (update_kr_stock_fundamentals.py --include-quarterly). "
            "With --use-xbrl-versions, earlier annual-report versions are annual events too."
        ),
    )
    parser.add_argument(
        "--allow-source-time-mismatch",
        action="store_true",
        help=(
            "Build even when the raw sources were not downloaded together with the disclosure "
            f"list (times in {DOWNLOAD_REPORT_FILE}); the problems are only printed (DATA-028)."
        ),
    )
    parser.add_argument(
        "--fix-unit-scale",
        action="store_true",
        help=(
            "Divide annual filings whose values are 1,000x or 1,000,000x too large (unit "
            "label errors, DATA-027), judged from each filing's comparative column against "
            "the previous fiscal year known at activation. Needs --use-xbrl-versions, the "
            f"prior columns in {XBRL_VALUES_FILE} and {QUARTERLY_VALUES_FILE}."
        ),
    )
    parser.add_argument(
        "--fact-items",
        default="",
        help=(
            "Comma list of name=tag (e.g. owners_net_income=ifrs-full_"
            "ProfitLossAttributableToOwnersOfParent). Each writes "
            f"{FACT_COLUMN_PREFIX}<name>.parquet: the annual-report value of that item code "
            f"from the facts table (dart_bulk_financials.py), per filing version like the other "
            "annual frames. Earlier versions need --use-xbrl-versions. With --include-quarterly also "
            f"{FACT_COLUMN_PREFIX}q_<name> (latest quarter's three months, or the quarter-end value of "
            f"a balance item) and {FACT_COLUMN_PREFIX}ttm_<name> (flow items). Names must not start "
            "with q_ or ttm_."
        ),
    )
    parser.add_argument(
        "--facts-dir",
        default="",
        help=f"Facts table folder. Defaults to <raw-dir>/{FACTS_DIR}.",
    )
    return parser.parse_args()


def _resolve(path: str | Path) -> Path:
    path = Path(path)
    return path if path.is_absolute() else ROOT / path


def _normalize_code(value: object) -> str:
    return str(value or "").strip().upper().zfill(6)


def _required_path(path: Path) -> Path:
    if not path.exists():
        raise FileNotFoundError(path)
    return path


def _load_calendar(
    source_cache_dir: Path,
    start: str,
    end: str,
) -> tuple[pd.DatetimeIndex, pd.Index]:
    trade_price = pd.read_parquet(_required_path(source_cache_dir / "trade_price.parquet"))
    trade_price.index = pd.to_datetime(trade_price.index).normalize()
    trade_price.columns = [_normalize_code(column) for column in trade_price.columns]
    trade_price = trade_price[~trade_price.index.duplicated(keep="last")].sort_index()
    if start:
        trade_price = trade_price.loc[trade_price.index >= pd.Timestamp(start).normalize()]
    if end:
        trade_price = trade_price.loc[trade_price.index <= pd.Timestamp(end).normalize()]
    if trade_price.empty or trade_price.shape[1] == 0:
        raise ValueError("trade_price calendar is empty after filtering")
    return trade_price.index, pd.Index(trade_price.columns)


def _load_raw_frames(raw_dir: Path) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    corp_map = pd.read_parquet(_required_path(raw_dir / CORP_MAP_FILE))
    disclosures = pd.read_parquet(_required_path(raw_dir / DISCLOSURE_FILE))
    summary = pd.read_parquet(_required_path(raw_dir / SUMMARY_FILE))
    for frame in (corp_map, disclosures, summary):
        for column in frame.columns:
            frame[column] = frame[column].fillna("").astype(str)
    return corp_map, disclosures, summary


def _extract_period_ym(report_name: object) -> str:
    return extract_period_ym(report_name)


def _select_final_annual_disclosures(disclosures: pd.DataFrame) -> pd.DataFrame:
    required = {"corp_code", "rcept_dt", "rcept_no", "report_nm"}
    missing = required - set(disclosures.columns)
    if missing:
        raise ValueError(f"Disclosure cache is missing columns: {sorted(missing)}")
    selected = disclosures.copy()
    selected["period_ym"] = selected["report_nm"].map(_extract_period_ym)
    selected["rcept_dt"] = selected["rcept_dt"].str.replace(r"\D", "", regex=True)
    selected = selected[
        selected["period_ym"].str.len().eq(6)
        & selected["rcept_dt"].str.len().eq(8)
        & selected["corp_code"].astype(bool)
    ].copy()
    if selected.empty:
        raise ValueError("No annual-report disclosures with parsable filing dates")
    selected = selected.sort_values(["corp_code", "period_ym", "rcept_dt", "rcept_no"])
    selected = selected.drop_duplicates(["corp_code", "period_ym"], keep="last")
    return selected[["corp_code", "period_ym", "rcept_dt", "rcept_no", "report_nm"]]


def _to_number(series: pd.Series) -> pd.Series:
    text = series.fillna("").astype(str).str.strip().str.replace(",", "", regex=False)
    negative = text.str.match(r"^\(.*\)$")
    text = text.str.replace(r"^\((.*)\)$", r"\1", regex=True)
    values = pd.to_numeric(text, errors="coerce")
    values.loc[negative & values.notna()] *= -1.0
    return values.astype("float64")


def _load_stock_issuance(raw_dir: Path) -> pd.DataFrame:
    frame = pd.read_parquet(_required_path(raw_dir / STOCK_ISSUANCE_FILE))
    for column in frame.columns:
        frame[column] = frame[column].fillna("").astype(str).str.strip()
    return frame


def merge_share_count_sources(data_go: pd.DataFrame, dart: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, object]]:
    """data.go.kr rows plus DART rows (structured, or report body) of receipts data.go.kr does not have.

    Both serve a report's latest correction under the same receipt number, so a receipt in both is
    one filing; its data.go.kr rows are kept, unless they have no counts at all, and the receipts
    whose counts differ are counted.
    """
    dart = dart.copy()
    for column in dart.columns:
        dart[column] = dart[column].fillna("").astype(str).str.strip()
    dart = merge_dart_sources(dart)
    classes = data_go[~data_go["dataSno"].isin({"101", "102"})]
    with_counts = set(classes.loc[classes["maxIssuStckTcnt"].astype(str).str.len().gt(0), "rcptNo"])
    shared = with_counts & set(dart["rcptNo"])
    values = ["dataSno", "maxIssuStckTcnt", "trsstcCnt", "otsstcCnt"]

    def counts(frame: pd.DataFrame) -> pd.Series:
        rows = frame[frame["rcptNo"].isin(shared) & ~frame["dataSno"].isin({"101", "102"})]
        return rows.groupby("rcptNo")[values[1:]].apply(lambda g: tuple(sorted(map(tuple, g.to_numpy()))))

    differing = int((counts(data_go).reindex(sorted(shared)) != counts(dart).reindex(sorted(shared))).sum())
    added = dart[~dart["rcptNo"].isin(shared)]
    kept = data_go[~data_go["rcptNo"].isin(set(added["rcptNo"]))]
    merged = pd.concat([kept, added.reindex(columns=data_go.columns, fill_value="")], ignore_index=True)
    return merged, {
        "dart_rows": int(len(dart)),
        "dart_receipts": int(dart["rcptNo"].nunique()),
        "receipts_in_both": len(shared),
        "receipts_in_both_with_different_counts": differing,
        "dart_receipts_added": int(added["rcptNo"].nunique()),
        "document_receipts_added": int(added.loc[added.get("source", pd.Series("", index=added.index)).eq("document"),
                                                 "rcptNo"].nunique()),
    }


def _canonical_outstanding(
    issued: pd.Series, raw_treasury: pd.Series, raw_outstanding: pd.Series
) -> tuple[pd.Series, pd.Series]:
    """Outstanding shares of share-count rows and whether the row supports them.

    Valid when treasury and outstanding both agree with the issued count, or one of them is
    given and lies within it; otherwise the outstanding count is missing.
    """
    both_consistent = (
        issued.gt(0.0)
        & raw_treasury.notna()
        & raw_outstanding.notna()
        & raw_treasury.between(0.0, issued)
        & raw_outstanding.between(0.0, issued)
        & (issued - raw_treasury).eq(raw_outstanding)
    )
    outstanding_only = (
        issued.gt(0.0)
        & raw_treasury.isna()
        & raw_outstanding.notna()
        & raw_outstanding.between(0.0, issued)
    )
    treasury_only = (
        issued.gt(0.0)
        & raw_treasury.notna()
        & raw_outstanding.isna()
        & raw_treasury.between(0.0, issued)
    )
    outstanding = pd.Series(np.nan, index=issued.index, dtype="float64")
    outstanding.loc[both_consistent | outstanding_only] = raw_outstanding.loc[both_consistent | outstanding_only]
    outstanding.loc[treasury_only] = issued.loc[treasury_only] - raw_treasury.loc[treasury_only]
    return outstanding, both_consistent | outstanding_only | treasury_only


def preferred_common_code(code: str) -> str:
    """The common share of a preferred listing: same first five characters, last one "0".

    Holds for every preferred code in marcap 2014-01-02..2026-12-24 (169, including 00088K-style
    codes) and for every ISIN in krx_isin_map, whose company part is the first five characters.
    """
    return f"{code[:5]}0"


def _preferred_issuance_events(rows: pd.DataFrame, marcap: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, object]]:
    """Outstanding-share ratio of listed preferred shares from DART share-count rows.

    DART files the preferred row under the common share's code, so a row is placed by its
    issued count on the statement trade date: equal to one listed preferred code of the
    company -> that code; else equal to the sum over the company's preferred codes not placed
    in the same filing (two or more) -> each of them gets the combined ratio, which splits
    the combined treasury shares in proportion to listed shares. A code with two rows of
    different ratios in one filing is left out. Codes no row fits have no event; the company
    frame then adds their listed value without deducting treasury shares and marks it.
    rows: stock_code (common), rcptNo, stacDt, statement_trade_date, fundamental_issued_shares,
    trsstcCnt, otsstcCnt. marcap: Date, Code, Stocks.
    """
    columns = ["activation_date", "stock_code", "rcptNo", "statement_date", "preferred_outstanding_share_ratio",
               "preferred_outstanding_share_available"]
    preferred = marcap[marcap["Code"].ne(marcap["Code"].map(preferred_common_code))].copy()
    preferred["common"] = preferred["Code"].map(preferred_common_code)
    rows = rows[rows["fundamental_issued_shares"].gt(0.0)].copy()
    outstanding, valid = _canonical_outstanding(
        rows["fundamental_issued_shares"], _to_number(rows["trsstcCnt"]), _to_number(rows["otsstcCnt"]))
    rows["ratio"] = outstanding.div(rows["fundamental_issued_shares"]).where(valid)
    rows["valid"] = valid.astype("float64")
    listed = rows[["stock_code", "rcptNo", "stacDt", "statement_trade_date"]].drop_duplicates().merge(
        preferred, left_on=["statement_trade_date", "stock_code"], right_on=["Date", "common"])
    filing = ["stock_code", "rcptNo", "stacDt"]
    single = rows.merge(listed, left_on=[*filing, "fundamental_issued_shares"], right_on=[*filing, "Stocks"])
    single = single.groupby([*filing, "Code"], as_index=False).agg(
        ratio=("ratio", "first"), valid=("valid", "first"), n_ratio=("ratio", "nunique"), n_valid=("valid", "nunique"))
    single = single[single["n_ratio"].le(1) & single["n_valid"].eq(1)]
    rest = listed.merge(single[[*filing, "Code"]], on=[*filing, "Code"], how="left", indicator=True)
    rest = rest[rest["_merge"].eq("left_only")]
    totals = rest.groupby(filing, as_index=False).agg(total=("Stocks", "sum"), n_codes=("Code", "size"))
    totals = totals[totals["n_codes"].ge(2)]
    combined = rows.merge(totals, left_on=[*filing, "fundamental_issued_shares"], right_on=[*filing, "total"])
    combined = combined.groupby(filing, as_index=False).agg(
        ratio=("ratio", "first"), valid=("valid", "first"), n_ratio=("ratio", "nunique"), n_valid=("valid", "nunique"))
    combined = combined[combined["n_ratio"].le(1) & combined["n_valid"].eq(1)]
    combined = combined.merge(rest[[*filing, "Code"]], on=filing)
    placed = pd.concat([single.assign(rule="single"), combined.assign(rule="combined")], ignore_index=True)
    report_date = pd.to_datetime(placed["rcptNo"].str.slice(0, 8), format="%Y%m%d", errors="coerce")
    placed = placed.assign(activation_date=report_date + pd.Timedelta(days=1)).dropna(subset=["activation_date"])
    placed = placed.sort_values(["activation_date", "Code", "stacDt", "rcptNo"]).drop_duplicates(
        ["activation_date", "Code"], keep="last")
    events = placed.rename(columns={"Code": "stock_code_preferred"})
    events = pd.DataFrame({
        "activation_date": events["activation_date"],
        "stock_code": events["stock_code_preferred"],
        "rcptNo": events["rcptNo"],
        "statement_date": pd.to_datetime(events["stacDt"], format="%Y%m%d", errors="coerce"),
        "preferred_outstanding_share_ratio": events["ratio"],
        "preferred_outstanding_share_available": events["valid"],
    }, columns=columns)
    filings_with_listed = listed[filing].drop_duplicates()
    placed_filings = placed[filing].drop_duplicates()
    diagnostics = {
        "filings_with_listed_preferred": int(len(filings_with_listed)),
        "filing_codes_with_listed_preferred": int(len(listed)),
        "placed_single": int(placed["rule"].eq("single").sum()),
        "placed_combined": int(placed["rule"].eq("combined").sum()),
        "placed_without_valid_outstanding": int(placed["valid"].eq(0.0).sum()),
        "filings_with_no_placed_code": int(len(filings_with_listed) - len(
            filings_with_listed.merge(placed_filings, on=filing))),
    }
    return events.reset_index(drop=True), diagnostics


def company_outstanding_market_cap(
    common_outstanding_market_cap: pd.DataFrame,
    market_cap: pd.DataFrame,
    preferred_ratio: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Common outstanding market cap plus the company's listed preferred shares net of treasury.

    A preferred code with a listed market cap but no known outstanding ratio adds its full listed
    value; the second frame is 1.0 where every listed preferred code of the company had a ratio
    (or there is none) and 0.0 where at least one did not. Both follow the common frame's blanks.
    All frames share index; preferred_ratio has the preferred columns.
    """
    common = common_outstanding_market_cap
    known = pd.DataFrame(1.0, index=common.index, columns=common.columns)
    total = common.copy()
    preferred_codes = [code for code in market_cap.columns
                       if code != preferred_common_code(code) and preferred_common_code(code) in common.columns]
    for code in preferred_codes:
        listed = market_cap[code].where(market_cap[code].gt(0.0))
        ratio = preferred_ratio[code] if code in preferred_ratio.columns else pd.Series(np.nan, index=common.index)
        value = listed.mul(ratio.fillna(1.0))
        parent = preferred_common_code(code)
        total[parent] = total[parent].add(value.fillna(0.0))
        known.loc[listed.notna() & ratio.isna(), parent] = 0.0
    return total, known.where(common.notna())


def _total_row_fallback(*, stock_issuance: pd.DataFrame, selected: pd.DataFrame, matched: pd.DataFrame,
                        match_count: pd.Series, corp_to_stock: dict[str, str], calendar: pd.DatetimeIndex,
                        marcap: pd.DataFrame, market_columns: pd.Index,
                        group_keys: list[str]) -> tuple[pd.DataFrame, dict[str, int]]:
    """Selected common rows with total rows put in where they stand for the common shares."""
    totals = stock_issuance[stock_issuance["dataSno"].eq("101")].copy()
    direct = totals["stckItmsCd"].where(totals["stckItmsCd"].str.len().eq(6), "")
    fallback = totals["corpSeNo"].map(corp_to_stock).fillna("")
    totals["stock_code"] = direct.where(direct.ne(""), fallback).map(
        lambda value: _normalize_code(value) if str(value).strip() else "")
    totals["statement_date"] = pd.to_datetime(totals["stacDt"], format="%Y%m%d", errors="coerce")
    positions = calendar.searchsorted(totals["statement_date"], side="right") - 1
    keep = (positions >= 0) & totals["statement_date"].notna() & totals["stock_code"].isin(market_columns)
    totals = totals[keep].copy()
    totals["statement_trade_date"] = calendar[positions[keep]]
    totals["fundamental_issued_shares"] = _to_number(totals["maxIssuStckTcnt"])
    totals = totals.merge(marcap, left_on=["statement_trade_date", "stock_code"], right_on=["Date", "Code"],
                          how="inner", validate="many_to_one")
    totals = totals[totals["fundamental_issued_shares"].eq(totals["Stocks"])].drop_duplicates(group_keys)
    _, total_valid = _canonical_outstanding(
        totals["fundamental_issued_shares"], _to_number(totals["trsstcCnt"]), _to_number(totals["otsstcCnt"]))
    _, selected_valid = _canonical_outstanding(
        selected["fundamental_issued_shares"], _to_number(selected["trsstcCnt"]), _to_number(selected["otsstcCnt"]))
    key = lambda frame: pd.MultiIndex.from_frame(frame[group_keys].astype(str))
    no_match = set(key(matched[match_count.eq(0)]))
    invalid = set(key(selected[~selected_valid.to_numpy()]))
    total_keys = key(totals)
    use_unmatched = totals[total_keys.isin(no_match)]
    use_invalid = totals[total_keys.isin(invalid) & total_valid.to_numpy()]
    replaced = set(key(use_invalid))
    kept = selected[~key(selected).isin(replaced)]
    added = pd.concat([use_unmatched, use_invalid], ignore_index=True).reindex(columns=selected.columns)
    added["share_count_match"] = True
    diagnostics = {"used_where_no_class_row_matched": int(len(use_unmatched)),
                   "used_where_class_counts_disagree": int(len(use_invalid))}
    return pd.concat([kept, added], ignore_index=True), diagnostics


def _build_stock_issuance_events(
    *,
    stock_issuance: pd.DataFrame,
    corp_map: pd.DataFrame,
    raw_dir: Path,
    index: pd.DatetimeIndex,
    market_columns: pd.Index,
    total_row_fallback: bool = False,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, object]]:
    """Common-share events, preferred-share outstanding-ratio events and diagnostics.

    total_row_fallback: when the total row (dataSno 101) of a receipt has an issued count equal to
    the listed common shares, every share of the receipt is common, so the total row stands for
    the common row where no class row matched (rows split by voting right, e.g. 002270) or the
    matched row's treasury and outstanding counts disagree (e.g. 011170 2016.03).
    """
    required = {
        "corpSeNo",
        "bizYear",
        "rcptNo",
        "dataSno",
        "stckItmsCd",
        "stacDt",
        "maxIssuStckTcnt",
        "trsstcCnt",
        "otsstcCnt",
    }
    missing = required - set(stock_issuance.columns)
    if missing:
        raise ValueError(
            f"Stock-issuance cache is missing columns: {sorted(missing)}"
        )

    events = stock_issuance[
        ~stock_issuance["dataSno"].isin({"101", "102"})
    ].copy()
    raw_detail_rows = len(events)

    mapping = corp_map[["stock_code", "corp_code"]].copy()
    mapping["stock_code"] = mapping["stock_code"].map(_normalize_code)
    mapping["corp_code"] = mapping["corp_code"].astype(str).str.strip().str.zfill(8)
    mapping = mapping[
        mapping["stock_code"].isin(market_columns)
        & mapping["corp_code"].ne("00000000")
    ].drop_duplicates("corp_code", keep="last")
    corp_to_stock = dict(zip(mapping["corp_code"], mapping["stock_code"]))

    direct_code = events["stckItmsCd"].where(
        events["stckItmsCd"].str.len().eq(6), ""
    )
    fallback_code = events["corpSeNo"].map(corp_to_stock).fillna("")
    events["stock_code"] = direct_code.where(
        direct_code.ne(""), fallback_code
    ).map(lambda value: _normalize_code(value) if str(value).strip() else "")
    events["statement_date"] = pd.to_datetime(
        events["stacDt"], format="%Y%m%d", errors="coerce"
    )

    calendar = pd.DatetimeIndex(index).normalize().sort_values().unique()
    positions = calendar.searchsorted(events["statement_date"], side="right") - 1
    candidate_mask = (
        (positions >= 0)
        & events["statement_date"].notna()
        & events["stock_code"].isin(market_columns)
    )
    events["statement_trade_date"] = pd.NaT
    events.loc[candidate_mask, "statement_trade_date"] = calendar[
        positions[candidate_mask]
    ]
    candidate_events = events[candidate_mask].copy()
    group_keys = ["stock_code", "rcptNo", "stacDt"]
    candidate_receipts = int(
        candidate_events[group_keys].drop_duplicates().shape[0]
    )

    statement_trade_dates = sorted(
        pd.DatetimeIndex(
            candidate_events["statement_trade_date"].dropna().unique()
        ).to_pydatetime()
    )
    marcap = pd.read_parquet(
        _required_path(raw_dir / MARCAP_FILE),
        columns=["Date", "Code", "Stocks"],
        filters=[("Date", "in", statement_trade_dates)],
    )
    marcap["Date"] = pd.to_datetime(marcap["Date"]).dt.normalize()
    marcap["Code"] = marcap["Code"].map(_normalize_code)
    marcap = marcap.sort_values(["Date", "Code"]).drop_duplicates(
        ["Date", "Code"], keep="last"
    )

    candidate_events["fundamental_issued_shares"] = _to_number(
        candidate_events["maxIssuStckTcnt"]
    )
    matched = candidate_events.merge(
        marcap,
        left_on=["statement_trade_date", "stock_code"],
        right_on=["Date", "Code"],
        how="left",
        validate="many_to_one",
    )
    matched["share_count_match"] = (
        matched["fundamental_issued_shares"].notna()
        & matched["Stocks"].notna()
        & matched["fundamental_issued_shares"].eq(matched["Stocks"])
    )
    match_count = matched.groupby(group_keys, dropna=False)[
        "share_count_match"
    ].transform("sum")
    ambiguous_rows = int(
        (matched["share_count_match"] & match_count.gt(1)).sum()
    )
    selected = matched[
        matched["share_count_match"] & match_count.eq(1)
    ].copy()
    total_row_diagnostics: dict[str, int] | None = None
    if total_row_fallback:
        selected, total_row_diagnostics = _total_row_fallback(
            stock_issuance=stock_issuance, selected=selected, matched=matched, match_count=match_count,
            corp_to_stock=corp_to_stock, calendar=calendar, marcap=marcap, market_columns=market_columns,
            group_keys=group_keys)

    issued = selected["fundamental_issued_shares"]
    canonical_outstanding, outstanding_valid = _canonical_outstanding(
        issued, _to_number(selected["trsstcCnt"]), _to_number(selected["otsstcCnt"])
    )
    canonical_treasury = issued - canonical_outstanding

    selected["fundamental_outstanding_shares"] = canonical_outstanding
    selected["fundamental_treasury_shares"] = canonical_treasury
    selected["fundamental_treasury_share_ratio"] = canonical_treasury.div(issued)
    selected["fundamental_outstanding_share_ratio"] = canonical_outstanding.div(
        issued
    )
    selected["fundamental_stock_issuance_available"] = 1.0
    selected["fundamental_outstanding_share_available"] = outstanding_valid.astype(
        "float64"
    )
    selected["report_date"] = pd.to_datetime(
        selected["rcptNo"].str.slice(0, 8),
        format="%Y%m%d",
        errors="coerce",
    )
    invalid_report_dates = int(selected["report_date"].isna().sum())
    selected = selected.dropna(subset=["report_date"]).copy()
    selected["activation_date"] = selected["report_date"] + pd.Timedelta(days=1)
    selected = selected.sort_values(
        [
            "activation_date",
            "stock_code",
            "statement_date",
            "rcptNo",
            "dataSno",
        ]
    ).drop_duplicates(["activation_date", "stock_code"], keep="last")

    unmatched = matched[~matched["share_count_match"]]
    diagnostics = {
        "raw_detail_rows": int(raw_detail_rows),
        "candidate_market_rows": int(len(candidate_events)),
        "candidate_receipts": candidate_receipts,
        "exact_share_match_rows": int(matched["share_count_match"].sum()),
        "ambiguous_match_rows": ambiguous_rows,
        "matched_event_rows": int(len(selected)),
        "matched_codes": int(selected["stock_code"].nunique()),
        "outstanding_valid_rows": int(
            selected["fundamental_outstanding_share_available"].sum()
        ),
        "outstanding_invalid_rows": int(
            selected["fundamental_outstanding_share_available"].eq(0.0).sum()
        ),
        "invalid_report_date_rows": invalid_report_dates,
        "matched_events_by_year": {
            str(year): int(count)
            for year, count in selected["bizYear"].value_counts().sort_index().items()
        },
        "unmatched_examples": unmatched[
            [
                "stock_code",
                "corpSeNo",
                "bizYear",
                "rcptNo",
                "stacDt",
                "maxIssuStckTcnt",
                "Stocks",
            ]
        ]
        .head(30)
        .astype(object)
        .where(lambda frame: frame.notna(), None)
        .to_dict("records"),
    }
    if total_row_diagnostics is not None:
        diagnostics["total_row_fallback"] = total_row_diagnostics
    preferred_events, diagnostics["preferred"] = _preferred_issuance_events(
        candidate_events, marcap[marcap["Code"].isin(market_columns)])
    return selected, preferred_events, diagnostics


def _load_stock_dividends(raw_dir: Path) -> pd.DataFrame:
    frame = pd.read_parquet(_required_path(raw_dir / STOCK_DIVIDEND_FILE))
    for column in frame.columns:
        frame[column] = frame[column].fillna("").astype(str).str.strip()
    return frame


def _build_dividend_events(
    *,
    stock_dividends: pd.DataFrame,
    corp_map: pd.DataFrame,
    raw_dir: Path,
    index: pd.DatetimeIndex,
    market_columns: pd.Index,
) -> tuple[pd.DataFrame, pd.DataFrame, set[str], dict[str, object]]:
    required = {
        "crno",
        "isinCd",
        "stckIssuCmpyNm",
        "scrsItmsKcd",
        "dvdnBasDt",
        "cashDvdnPayDt",
        "stckDvdnRcd",
        "stckGenrDvdnAmt",
    }
    missing = required - set(stock_dividends.columns)
    if missing:
        raise ValueError(
            f"Stock-dividend cache is missing columns: {sorted(missing)}"
        )

    mapping = corp_map[["stock_code", "jurir_no"]].copy()
    mapping["stock_code"] = mapping["stock_code"].map(_normalize_code)
    mapping["jurir_no"] = (
        mapping["jurir_no"].astype(str).str.strip().str.replace(r"\D", "", regex=True)
    )
    mapping = mapping[
        mapping["stock_code"].isin(market_columns)
        & mapping["jurir_no"].str.len().eq(13)
    ].drop_duplicates("jurir_no", keep="last")
    crno_to_stock = dict(zip(mapping["jurir_no"], mapping["stock_code"]))

    common = stock_dividends[
        stock_dividends["scrsItmsKcd"].eq("0101")
    ].copy()
    isin = common["isinCd"].astype(str).str.strip().str.upper()
    direct_code = isin.str.extract(
        r"^KR7(?P<stock_code>\d{6})[A-Z0-9]{3}$",
        expand=False,
    )
    fallback_code = common["crno"].map(crno_to_stock).fillna("")
    common["stock_code"] = direct_code.where(
        direct_code.notna(), fallback_code
    ).fillna("")
    common["stock_code"] = common["stock_code"].map(
        lambda value: _normalize_code(value) if str(value).strip() else ""
    )
    mapped_common = common[common["stock_code"].isin(market_columns)].copy()
    covered_codes = set(mapped_common["stock_code"])

    amount = _to_number(mapped_common["stckGenrDvdnAmt"])
    payment_date = pd.to_datetime(
        mapped_common["cashDvdnPayDt"],
        format="%Y%m%d",
        errors="coerce",
    )
    record_date = pd.to_datetime(
        mapped_common["dvdnBasDt"],
        format="%Y%m%d",
        errors="coerce",
    )
    candidate_cash = (
        mapped_common["stckDvdnRcd"].isin({"02", "03"})
        & amount.gt(0.0)
        & record_date.notna()
    )
    payment_rows = mapped_common[candidate_cash].copy()
    payment_rows["fundamental_cash_dividend_per_share"] = amount[candidate_cash]
    payment_rows["payment_date"] = payment_date[candidate_cash]
    payment_rows["record_date"] = record_date[candidate_cash]
    payment_rows["activation_date"] = (
        payment_rows["payment_date"] + pd.Timedelta(days=1)
    )

    calendar = pd.DatetimeIndex(index).normalize().sort_values().unique()
    positions = (
        calendar.searchsorted(payment_rows["record_date"], side="right") - 1
    )
    record_date_in_range = (
        (positions >= 0)
        & payment_rows["record_date"].le(calendar.max())
    )
    payment_rows["record_trade_date"] = pd.NaT
    payment_rows.loc[record_date_in_range, "record_trade_date"] = calendar[
        positions[record_date_in_range]
    ]
    record_trade_dates = sorted(
        pd.DatetimeIndex(
            payment_rows["record_trade_date"].dropna().unique()
        ).to_pydatetime()
    )
    marcap = pd.read_parquet(
        _required_path(raw_dir / MARCAP_FILE),
        columns=["Date", "Code", "Stocks"],
        filters=[("Date", "in", record_trade_dates)],
    )
    marcap["Date"] = pd.to_datetime(marcap["Date"]).dt.normalize()
    marcap["Code"] = marcap["Code"].map(_normalize_code)
    marcap = marcap.sort_values(["Date", "Code"]).drop_duplicates(
        ["Date", "Code"], keep="last"
    )
    payment_rows = payment_rows.merge(
        marcap,
        left_on=["record_trade_date", "stock_code"],
        right_on=["Date", "Code"],
        how="left",
        validate="many_to_one",
    )
    payment_rows["record_share_count"] = pd.to_numeric(
        payment_rows["Stocks"], errors="coerce"
    )
    valid_share_count = payment_rows["record_share_count"].gt(0.0)
    usable_payment = payment_rows["payment_date"].notna()
    missing_record_share_rows = int(
        (usable_payment & ~valid_share_count).sum()
    )
    payment_rows["fundamental_cash_dividend_amount_proxy"] = (
        payment_rows["fundamental_cash_dividend_per_share"]
        * payment_rows["record_share_count"].where(valid_share_count)
    )
    events = payment_rows[usable_payment & valid_share_count].copy()
    events = (
        events.groupby(["activation_date", "stock_code"], as_index=False)
        .agg(
            fundamental_cash_dividend_amount_proxy=(
                "fundamental_cash_dividend_amount_proxy",
                "sum",
            ),
            payment_date=("payment_date", "max"),
            payment_event_count=("isinCd", "size"),
        )
        .sort_values(["activation_date", "stock_code"])
    )

    unmatched = common[~common["stock_code"].isin(market_columns)]
    diagnostics = {
        "raw_rows": int(len(stock_dividends)),
        "common_share_rows": int(len(common)),
        "mapped_common_share_rows": int(len(mapped_common)),
        "source_covered_codes": int(len(covered_codes)),
        "candidate_positive_cash_rows": int(candidate_cash.sum()),
        "usable_cash_payment_rows": int(
            (candidate_cash & payment_date.notna()).sum()
        ),
        "cash_payment_events": int(len(events)),
        "cash_payment_codes": int(events["stock_code"].nunique()),
        "missing_record_share_rows": missing_record_share_rows,
        "multi_payment_same_day_events": int(
            events["payment_event_count"].gt(1).sum()
        ),
        "payment_date_start": (
            events["payment_date"].min().date().isoformat()
            if not events.empty
            else None
        ),
        "payment_date_end": (
            events["payment_date"].max().date().isoformat()
            if not events.empty
            else None
        ),
        "unmatched_examples": unmatched[
            ["isinCd", "crno", "stckIssuCmpyNm", "dvdnBasDt"]
        ]
        .head(30)
        .to_dict("records"),
    }
    return events, payment_rows, covered_codes, diagnostics


def _build_dividend_ttm_frames(
    *,
    events: pd.DataFrame,
    covered_codes: set[str],
    index: pd.DatetimeIndex,
    columns: pd.Index,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    values = np.full((len(index), len(columns)), np.nan, dtype="float32")
    column_positions = {code: position for position, code in enumerate(columns)}
    covered_positions = [
        column_positions[code]
        for code in covered_codes
        if code in column_positions
    ]
    trade_dates = pd.DatetimeIndex(index).normalize()
    warmup_mask = trade_dates >= (
        trade_dates.min() + pd.DateOffset(months=DIVIDEND_TTM_MONTHS)
    )
    if covered_positions:
        values[np.ix_(warmup_mask, covered_positions)] = 0.0

    trade_ns = trade_dates.asi8
    cutoff_ns = (
        trade_dates - pd.DateOffset(months=DIVIDEND_TTM_MONTHS)
    ).asi8
    for stock_code, group in events.groupby("stock_code", sort=False):
        position = column_positions.get(stock_code)
        if position is None:
            continue
        grouped = (
            group.groupby("activation_date")[
                "fundamental_cash_dividend_amount_proxy"
            ]
            .sum()
            .sort_index()
        )
        event_dates_ns = pd.DatetimeIndex(grouped.index).asi8
        event_amounts = grouped.to_numpy(dtype="float64", copy=False)
        cumulative = np.concatenate(([0.0], np.cumsum(event_amounts)))
        right = np.searchsorted(event_dates_ns, trade_ns, side="right")
        left = np.searchsorted(event_dates_ns, cutoff_ns, side="right")
        rolling_values = (cumulative[right] - cumulative[left]).astype("float32")
        values[warmup_mask, position] = rolling_values[warmup_mask]

    ttm = pd.DataFrame(values, index=index, columns=columns)
    available = ttm.notna().astype("float32")
    return ttm, available


def _build_dividend_latest_fy_frames(
    *,
    payment_rows: pd.DataFrame,
    annual_events: pd.DataFrame,
    covered_codes: set[str],
    index: pd.DatetimeIndex,
    columns: pd.Index,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, object]]:
    required_annual = {
        "stock_code",
        "bizYear",
        "basDt",
        "activation_date",
    }
    missing_annual = required_annual - set(annual_events.columns)
    if missing_annual:
        raise ValueError(
            f"Annual fundamental events are missing columns: {sorted(missing_annual)}"
        )

    periods = annual_events[
        ["stock_code", "bizYear", "basDt", "activation_date"]
    ].copy()
    periods["stock_code"] = periods["stock_code"].map(_normalize_code)
    periods["fiscal_year"] = periods["bizYear"].astype(str).str.strip()
    periods["fiscal_end"] = pd.to_datetime(
        periods["basDt"], format="%Y%m%d", errors="coerce"
    )
    periods["report_activation_date"] = pd.to_datetime(
        periods["activation_date"], errors="coerce"
    ).dt.normalize()
    periods = periods[
        periods["stock_code"].isin(covered_codes)
        & periods["fiscal_year"].ne("")
        & periods["fiscal_end"].notna()
        & periods["report_activation_date"].notna()
    ].copy()
    periods = periods.sort_values(
        [
            "stock_code",
            "fiscal_end",
            "report_activation_date",
        ]
    ).drop_duplicates(["stock_code", "fiscal_year"], keep="last")
    periods["previous_fiscal_end"] = periods.groupby("stock_code")[
        "fiscal_end"
    ].shift()
    first_period = periods["previous_fiscal_end"].isna()
    periods.loc[first_period, "previous_fiscal_end"] = (
        periods.loc[first_period, "fiscal_end"] - pd.DateOffset(years=1)
    )

    assigned_parts: list[pd.DataFrame] = []
    assigned_rows = 0
    for stock_code, stock_payments in payment_rows.groupby(
        "stock_code", sort=False
    ):
        stock_periods = periods[
            periods["stock_code"].eq(stock_code)
        ].sort_values("fiscal_end")
        if stock_periods.empty:
            continue
        fiscal_ends = stock_periods["fiscal_end"].to_numpy(
            dtype="datetime64[ns]"
        )
        record_dates = stock_payments["record_date"].to_numpy(
            dtype="datetime64[ns]"
        )
        positions = np.searchsorted(fiscal_ends, record_dates, side="left")
        valid_positions = positions < len(stock_periods)
        if not bool(valid_positions.any()):
            continue
        selected_rows = np.flatnonzero(valid_positions)
        selected_period_positions = positions[valid_positions]
        assigned = stock_payments.iloc[selected_rows].copy()
        selected_periods = stock_periods.iloc[selected_period_positions]
        assigned["fiscal_year"] = selected_periods[
            "fiscal_year"
        ].to_numpy()
        assigned["period_start_exclusive"] = selected_periods[
            "previous_fiscal_end"
        ].to_numpy()
        within_period = assigned["record_date"].gt(
            assigned["period_start_exclusive"]
        )
        assigned = assigned[within_period].copy()
        assigned_rows += len(assigned)
        if not assigned.empty:
            assigned_parts.append(assigned)

    if assigned_parts:
        assigned_payments = pd.concat(assigned_parts, ignore_index=True)
    else:
        assigned_payments = payment_rows.iloc[0:0].copy()
        assigned_payments["fiscal_year"] = pd.Series(dtype="object")

    assigned_payments["event_complete"] = (
        assigned_payments["payment_date"].notna()
        & assigned_payments[
            "fundamental_cash_dividend_amount_proxy"
        ].notna()
    )
    if assigned_payments.empty:
        fiscal_payments = pd.DataFrame(
            columns=[
                "stock_code",
                "fiscal_year",
                "cash_event_count",
                "complete_cash_event_count",
                "fundamental_cash_dividend_latest_fy_amount_proxy",
                "last_payment_activation_date",
            ]
        )
    else:
        fiscal_payments = (
            assigned_payments.groupby(
                ["stock_code", "fiscal_year"], as_index=False
            )
            .agg(
                cash_event_count=("isinCd", "size"),
                complete_cash_event_count=("event_complete", "sum"),
                fundamental_cash_dividend_latest_fy_amount_proxy=(
                    "fundamental_cash_dividend_amount_proxy",
                    lambda values: values.sum(min_count=1),
                ),
                last_payment_activation_date=("activation_date", "max"),
            )
        )

    fiscal_events = periods.merge(
        fiscal_payments,
        on=["stock_code", "fiscal_year"],
        how="left",
        validate="one_to_one",
    )
    fiscal_events["cash_event_count"] = (
        fiscal_events["cash_event_count"].fillna(0).astype("int64")
    )
    fiscal_events["complete_cash_event_count"] = (
        fiscal_events["complete_cash_event_count"].fillna(0).astype("int64")
    )
    fiscal_events["event_complete"] = fiscal_events[
        "cash_event_count"
    ].eq(fiscal_events["complete_cash_event_count"])
    no_cash_dividend = fiscal_events["cash_event_count"].eq(0)
    fiscal_events.loc[
        no_cash_dividend,
        "fundamental_cash_dividend_latest_fy_amount_proxy",
    ] = 0.0

    positive_complete = (
        fiscal_events["event_complete"]
        & fiscal_events["cash_event_count"].gt(0)
    )
    payment_or_report = pd.concat(
        [
            fiscal_events["report_activation_date"],
            pd.to_datetime(
                fiscal_events["last_payment_activation_date"],
                errors="coerce",
            ),
        ],
        axis=1,
    ).max(axis=1)
    fiscal_events["activation_date"] = fiscal_events[
        "report_activation_date"
    ]
    fiscal_events.loc[positive_complete, "activation_date"] = (
        payment_or_report[positive_complete]
    )
    fiscal_events["fundamental_cash_dividend_latest_fy_available"] = (
        fiscal_events["event_complete"].astype("float32")
    )
    fiscal_events.loc[
        ~fiscal_events["event_complete"],
        "fundamental_cash_dividend_latest_fy_amount_proxy",
    ] = 0.0

    amount = _event_to_wide(
        fiscal_events,
        value_column="fundamental_cash_dividend_latest_fy_amount_proxy",
        index=index,
        columns=columns,
        period_column="fiscal_end",
    )
    available = _event_to_wide(
        fiscal_events,
        value_column="fundamental_cash_dividend_latest_fy_available",
        index=index,
        columns=columns,
        dtype="float32",
        period_column="fiscal_end",
    )
    amount = amount.where(available.eq(1.0))

    diagnostics = {
        "fiscal_period_rows": int(len(fiscal_events)),
        "fiscal_period_codes": int(fiscal_events["stock_code"].nunique()),
        "assigned_positive_cash_rows": int(assigned_rows),
        "unassigned_positive_cash_rows": int(len(payment_rows) - assigned_rows),
        "complete_fiscal_period_rows": int(
            fiscal_events["event_complete"].sum()
        ),
        "incomplete_fiscal_period_rows": int(
            (~fiscal_events["event_complete"]).sum()
        ),
        "zero_dividend_fiscal_period_rows": int(
            (fiscal_events["event_complete"] & no_cash_dividend).sum()
        ),
        "positive_dividend_fiscal_period_rows": int(
            positive_complete.sum()
        ),
    }
    return amount, available, diagnostics


def _build_latest_fy_net_share_supply_frames(
    *,
    annual_events: pd.DataFrame,
    stock_issuance_events: pd.DataFrame,
    split_adjusted_issued_shares: pd.DataFrame,
    index: pd.DatetimeIndex,
    columns: pd.Index,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, object]]:
    required_annual = {
        "stock_code",
        "bizYear",
        "basDt",
        "rcept_no",
        "activation_date",
    }
    missing_annual = required_annual - set(annual_events.columns)
    if missing_annual:
        raise ValueError(
            f"Annual fundamental events are missing columns: {sorted(missing_annual)}"
        )
    required_issuance = {
        "stock_code",
        "bizYear",
        "stacDt",
        "rcptNo",
        "fundamental_outstanding_share_ratio",
    }
    missing_issuance = required_issuance - set(stock_issuance_events.columns)
    if missing_issuance:
        raise ValueError(
            "Stock-issuance events are missing columns: "
            f"{sorted(missing_issuance)}"
        )

    periods = annual_events[
        [
            "stock_code",
            "bizYear",
            "basDt",
            "rcept_no",
            "activation_date",
        ]
    ].copy()
    periods["stock_code"] = periods["stock_code"].map(_normalize_code)
    periods["fiscal_year"] = pd.to_numeric(
        periods["bizYear"], errors="coerce"
    )
    periods["fiscal_end"] = pd.to_datetime(
        periods["basDt"], format="%Y%m%d", errors="coerce"
    )
    periods["activation_date"] = pd.to_datetime(
        periods["activation_date"], errors="coerce"
    ).dt.normalize()
    periods["rcept_no"] = periods["rcept_no"].astype(str).str.strip()
    periods = periods[
        periods["stock_code"].isin(columns)
        & periods["fiscal_year"].notna()
        & periods["fiscal_end"].notna()
        & periods["activation_date"].notna()
        & periods["rcept_no"].ne("")
    ].copy()
    periods = periods.sort_values(
        ["stock_code", "fiscal_end", "activation_date", "rcept_no"]
    ).drop_duplicates(["stock_code", "fiscal_year"], keep="last")

    issuance = stock_issuance_events[
        [
            "stock_code",
            "bizYear",
            "stacDt",
            "rcptNo",
            "fundamental_outstanding_share_ratio",
        ]
    ].copy()
    issuance["stock_code"] = issuance["stock_code"].map(_normalize_code)
    issuance["fiscal_year"] = pd.to_numeric(
        issuance["bizYear"], errors="coerce"
    )
    issuance["stacDt"] = (
        issuance["stacDt"].astype(str).str.replace(r"\D", "", regex=True)
    )
    issuance["rcptNo"] = issuance["rcptNo"].astype(str).str.strip()
    issuance = issuance.sort_values(
        ["stock_code", "fiscal_year", "stacDt", "rcptNo"]
    ).drop_duplicates(
        ["stock_code", "fiscal_year", "stacDt", "rcptNo"],
        keep="last",
    )
    periods = periods.merge(
        issuance.assign(exact_issuance_match=1.0),
        left_on=["stock_code", "fiscal_year", "basDt", "rcept_no"],
        right_on=["stock_code", "fiscal_year", "stacDt", "rcptNo"],
        how="left",
        validate="one_to_one",
    )

    calendar = pd.DatetimeIndex(index).normalize()
    fiscal_end_positions = (
        calendar.searchsorted(periods["fiscal_end"], side="right") - 1
    )
    column_positions = {
        str(code): position for position, code in enumerate(columns)
    }
    market_positions = periods["stock_code"].map(column_positions)
    lookup_valid = (
        periods["exact_issuance_match"].eq(1.0)
        & (fiscal_end_positions >= 0)
        & (fiscal_end_positions < len(calendar))
        & market_positions.notna()
        & periods["fundamental_outstanding_share_ratio"].gt(0.0)
        & periods["fundamental_outstanding_share_ratio"].le(1.0)
    )
    periods["split_adjusted_outstanding_shares"] = np.nan
    if bool(lookup_valid.any()):
        values = split_adjusted_issued_shares.reindex(
            index=index, columns=columns
        ).to_numpy(dtype="float64", copy=False)
        periods.loc[
            lookup_valid,
            "split_adjusted_outstanding_shares",
        ] = values[
            fiscal_end_positions[lookup_valid],
            market_positions[lookup_valid].astype("int64"),
        ] * periods.loc[
            lookup_valid,
            "fundamental_outstanding_share_ratio",
        ]

    periods = periods.sort_values(
        ["stock_code", "fiscal_end", "activation_date"]
    )
    periods["previous_fiscal_year"] = periods.groupby("stock_code")[
        "fiscal_year"
    ].shift()
    periods["previous_adjusted_outstanding_shares"] = periods.groupby(
        "stock_code"
    )["split_adjusted_outstanding_shares"].shift()
    current_shares = periods["split_adjusted_outstanding_shares"]
    previous_shares = periods["previous_adjusted_outstanding_shares"]
    consecutive_year = periods["fiscal_year"].eq(
        periods["previous_fiscal_year"] + 1.0
    )
    valid_change = (
        consecutive_year
        & current_shares.gt(0.0)
        & previous_shares.gt(0.0)
    )
    periods["fundamental_net_share_supply_latest_fy_change"] = (
        current_shares.div(previous_shares).sub(1.0)
    ).where(valid_change)
    periods["fundamental_net_share_supply_latest_fy_available"] = (
        valid_change.astype("float32")
    )
    periods["change_for_wide"] = periods[
        "fundamental_net_share_supply_latest_fy_change"
    ].fillna(0.0)

    change = _event_to_wide(
        periods,
        value_column="change_for_wide",
        index=index,
        columns=columns,
        period_column="fiscal_end",
    )
    available = _event_to_wide(
        periods,
        value_column="fundamental_net_share_supply_latest_fy_available",
        index=index,
        columns=columns,
        dtype="float32",
        period_column="fiscal_end",
    )
    change = change.where(available.eq(1.0))
    diagnostics = {
        "annual_period_rows": int(len(periods)),
        "exact_issuance_match_rows": int(
            periods["exact_issuance_match"].eq(1.0).sum()
        ),
        "valid_change_rows": int(valid_change.sum()),
        "invalid_change_rows": int((~valid_change).sum()),
        "valid_change_codes": int(
            periods.loc[valid_change, "stock_code"].nunique()
        ),
    }
    return change, available, diagnostics


def _select_financial_statements(summary: pd.DataFrame) -> pd.DataFrame:
    required = {"crno", "bizYear", "basDt", "fnclDcd", *RAW_VALUE_COLUMNS.values()}
    missing = required - set(summary.columns)
    if missing:
        raise ValueError(f"Financial summary cache is missing columns: {sorted(missing)}")
    selected = summary.copy()
    selected["fnclDcd"] = selected["fnclDcd"].astype(str).str.strip()
    selected = selected[selected["fnclDcd"].isin({"110", "120"})].copy()
    selected["statement_preference"] = selected["fnclDcd"].map({"110": 0, "120": 1})
    selected["basDt"] = selected["basDt"].str.replace(r"\D", "", regex=True)
    selected = selected[selected["basDt"].str.len().eq(8) & selected["crno"].astype(bool)]
    selected = selected.sort_values(
        ["crno", "bizYear", "basDt", "statement_preference"]
    ).drop_duplicates(["crno", "bizYear", "basDt"], keep="first")
    for output_column, raw_column in RAW_VALUE_COLUMNS.items():
        values = _to_number(selected[raw_column])
        if output_column in ZERO_AS_MISSING_COLUMNS:
            values = values.mask(values.eq(0.0))
        selected[output_column] = values
    selected["fundamental_statement_type"] = pd.to_numeric(
        selected["fnclDcd"], errors="coerce"
    )
    selected["fundamental_financial_year"] = pd.to_numeric(
        selected["bizYear"], errors="coerce"
    )
    selected["period_ym"] = selected["basDt"].str.slice(0, 6)
    return selected


def _sub_annual_flags(
    corp_code: pd.Series, bas_dt: pd.Series, disclosures: pd.DataFrame
) -> tuple[np.ndarray, np.ndarray]:
    """(aggregated, short) per row for _mask_sub_annual_statements: aggregated = another
    annual-report period of the company ends earlier in the same calendar year; short = the
    previous period ends fewer than SUB_ANNUAL_PERIOD_DAYS days earlier (and not aggregated)."""
    versions = annual_filing_versions(disclosures)
    month_end = pd.offsets.MonthEnd(0)
    periods = versions[["corp_code", "period_ym"]].drop_duplicates()
    periods = pd.DataFrame(
        {
            "corp_code": periods["corp_code"].to_numpy(),
            "_period_end": pd.to_datetime(periods["period_ym"], format="%Y%m") + month_end,
        }
    )
    period_ym = bas_dt.astype(str).str.slice(0, 6)
    fiscal_end = pd.to_datetime(period_ym, format="%Y%m", errors="coerce") + month_end
    rows = pd.DataFrame(
        {"_row": np.arange(len(bas_dt)), "corp_code": corp_code.to_numpy(), "_fiscal_end": fiscal_end.to_numpy()}
    )
    earlier = rows.merge(periods, on="corp_code", how="inner")
    earlier = earlier[earlier["_period_end"] < earlier["_fiscal_end"]]
    previous_end = earlier.groupby("_row")["_period_end"].max()
    gap_days = (rows.set_index("_row")["_fiscal_end"] - previous_end.reindex(rows["_row"]).to_numpy()).dt.days

    multi = multi_period_year_periods(versions)
    aggregated = np.array([key in multi for key in zip(corp_code, period_ym)], dtype=bool)
    short = gap_days.lt(SUB_ANNUAL_PERIOD_DAYS).to_numpy() & ~aggregated
    return aggregated, short


def _mask_sub_annual_statements(
    statements: pd.DataFrame, disclosures: pd.DataFrame
) -> tuple[pd.DataFrame, dict[str, object]]:
    """Blank summary values that do not describe one full fiscal year (DATA-024, DATA-025).

    Fiscal-period ends come from the annual-report periods in the filing list; only
    periods ending before a row's own fiscal end are used.
    - Another period ending earlier in the same calendar year (multi_period_year_periods:
      REITs with 6- or 3-month periods, a fiscal-month change): the whole summary row is
      blanked. With --use-xbrl-versions the final filing's XBRL then supplies the
      point-in-time items; its revenue and profits are not annual and stay missing.
    - Otherwise a previous period ending fewer than SUB_ANNUAL_PERIOD_DAYS days earlier (a
      short transition year): revenue and profits cover only that short period and are
      blanked; point-in-time items (assets, liabilities, equity, capital) stay.
    """
    out = statements.copy()
    aggregated, short = _sub_annual_flags(out["corp_code"], out["basDt"], disclosures)
    for column in RAW_VALUE_COLUMNS:
        out.loc[aggregated, column] = np.nan
    for column in FLOW_VALUE_COLUMNS:
        out.loc[short, column] = np.nan
    example_columns = ["stock_code", "basDt"]
    diagnostics = {
        "rule": (
            "summary rows with another annual-report period earlier in the same calendar year "
            "are blanked (point-in-time items may come from the final filing's XBRL); rows "
            f"ending < {SUB_ANNUAL_PERIOD_DAYS} days after the previous period have revenue "
            "and profits blanked"
        ),
        "multi_period_year_rows": int(aggregated.sum()),
        "multi_period_year_codes": int(out.loc[aggregated, "stock_code"].nunique()),
        "short_period_rows": int(short.sum()),
        "short_period_codes": int(out.loc[short, "stock_code"].nunique()),
        "short_period_examples": out.loc[short, example_columns].head(20).to_dict("records"),
    }
    return out, diagnostics


def _financial_sector_flag(
    corp_map: pd.DataFrame,
    industry_id: pd.DataFrame,
    industry_labels: dict[str, str],
    *,
    index: pd.DatetimeIndex,
    columns: pd.Index,
    market_code: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, object]]:
    """1.0 for banks, insurers, securities firms, other financial companies and REITs.

    With market_code (point-in-time, 1 = KOSPI): on KOSPI dates an other-finance label needs a
    financial OpenDART code (FINANCIAL_KSIC_PREFIXES). CHECKED_NON_FINANCIAL_649 companies are
    non-financial on every date. A preferred line without its own corp-map row takes the code and
    name of its common share (first five characters + "0").

    The industry is the latest KRX snapshot on or before each date (industry_id). A
    company labelled other-finance (기타금융, KOSDAQ 금융) is not financial when its
    OpenDART industry code is the holding-company code and its name lacks "금융지주"
    (a non-financial holding company such as SK or CJ). REITs are flagged on every date
    by name. A date before any snapshot of a stock counts as non-financial unless REIT.
    """
    if "induty_code" not in corp_map.columns:
        raise ValueError(
            "The corp map has no induty_code; run update_kr_stock_fundamentals.py "
            "--company-industry-only first"
        )
    names = corp_map.assign(stock_code=corp_map["stock_code"].map(_normalize_code)).drop_duplicates(
        "stock_code", keep="last"
    ).set_index("stock_code")
    corp_name = names["corp_name"].reindex(columns).fillna("").astype(str)
    induty = names["induty_code"].reindex(columns).fillna("").astype(str).str.strip()
    common = pd.Index([preferred_common_code(code) for code in columns])
    if market_code is not None:
        common_name = names["corp_name"].reindex(common).fillna("").astype(str).to_numpy()
        common_induty = names["induty_code"].reindex(common).fillna("").astype(str).str.strip().to_numpy()
        corp_name = corp_name.where(corp_name.ne(""), common_name)
        induty = induty.where(induty.ne(""), common_induty)
    reit = corp_name.str.contains(REIT_NAME, regex=False)
    non_financial_holding = induty.eq(HOLDING_COMPANY_KSIC) & ~corp_name.str.contains(
        FINANCIAL_HOLDING_NAME, regex=False
    )

    ids = industry_id.reindex(index=index, columns=columns).ffill()
    financial_ids = [float(key) for key, label in industry_labels.items() if label in FINANCIAL_INDUSTRIES]
    other_ids = [float(key) for key, label in industry_labels.items() if label in OTHER_FINANCE_INDUSTRIES]
    financial = ids.isin(financial_ids).to_numpy()
    other = ids.isin(other_ids).to_numpy() & ~non_financial_holding.to_numpy()[None, :]
    other_before = other
    checked = pd.Series(common.isin(list(CHECKED_NON_FINANCIAL_649)), index=columns)
    kospi = None
    if market_code is not None:
        kospi = market_code.reindex(index=index, columns=columns).eq(KOSPI_MARKET_CODE).to_numpy()
        operating_code = induty.ne("") & ~induty.str[:2].isin(FINANCIAL_KSIC_PREFIXES)
        other = other & ~checked.to_numpy()[None, :] & ~(kospi & operating_code.to_numpy()[None, :])
    flag = financial | other | reit.to_numpy()[None, :]
    frame = pd.DataFrame(flag.astype("float32"), index=index, columns=columns)

    last = frame.iloc[-1]
    held_back = pd.Series(ids.isin(other_ids).to_numpy().any(axis=0), index=columns) & non_financial_holding
    diagnostics = {
        "rule": (
            "KRX industry 은행/보험/증권, or 기타금융/금융 unless OpenDART KSIC "
            f"{HOLDING_COMPANY_KSIC} without '{FINANCIAL_HOLDING_NAME}' in the name; "
            f"REITs ('{REIT_NAME}' in the name) on every date; KSIC is the current profile"
            + ("; on KOSPI dates other finance needs KSIC 64-66, checked 649 holding companies are non-financial"
               if market_code is not None else "")
        ),
        "flagged_codes_any_date": int(frame.any().sum()),
        "flagged_codes_last_date": int(last.sum()),
        "reit_codes": int(reit.sum()),
        "non_financial_holding_codes_kept": int(held_back.sum()),
        "other_finance_codes_without_induty_code": int(
            (pd.Series(ids.isin(other_ids).to_numpy().any(axis=0), index=columns) & induty.eq("")).sum()
        ),
    }
    if kospi is not None:
        cleared = pd.Series((other_before & ~other).any(axis=0), index=columns)
        unchecked_649 = pd.Series((other & kospi).any(axis=0), index=columns) & induty.eq("649")
        diagnostics["other_finance_codes_cleared"] = int(cleared.sum())
        diagnostics["checked_non_financial_649_codes"] = int((checked & cleared).sum())
        # Shown so that a new KOSPI holding company coded 649 is noticed and read (DATA-046).
        diagnostics["kospi_other_finance_649_unchecked"] = {
            code: corp_name[code] for code in columns[unchecked_649.to_numpy()]
        }
    return frame, diagnostics


def _reporting_currency(events: pd.DataFrame) -> pd.Series:
    if "curCd" not in events.columns:
        return pd.Series(REPORTING_CURRENCY, index=events.index)
    return events["curCd"].fillna("").astype(str).str.strip().replace("", REPORTING_CURRENCY)


def _safe_ratio(numerator: pd.Series, denominator: pd.Series, *, positive: bool) -> pd.Series:
    valid = denominator.gt(0.0) if positive else denominator.ne(0.0)
    out = numerator.div(denominator.where(valid))
    return out.replace([np.inf, -np.inf], np.nan)


def _attach_beginning_total_equity(
    events: pd.DataFrame,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Previous fiscal-year equity as known when each event activates.

    For every event, the latest event of fiscal year - 1 (same stock) that was
    already activated on the event's activation date is used, when its
    statement type matches and its equity is present. With filing versions
    this picks the version of the previous year known at that time.
    """
    required = {
        "stock_code",
        "fundamental_financial_year",
        "fundamental_statement_type",
        "fundamental_total_equity",
        "activation_date",
        "basDt",
    }
    missing = required - set(events.columns)
    if missing:
        raise ValueError(
            "Beginning-equity calculation is missing columns: "
            f"{sorted(missing)}"
        )

    ordered = events.copy().reset_index(drop=True)
    year = pd.to_numeric(ordered["fundamental_financial_year"], errors="coerce").astype("float64")
    left = pd.DataFrame(
        {
            "_row": np.arange(len(ordered)),
            "stock_code": ordered["stock_code"].astype(str),
            "_year": (year - 1.0).fillna(-1.0),
            "activation_date": pd.to_datetime(ordered["activation_date"]),
        }
    ).sort_values(["activation_date", "_row"], kind="mergesort")
    right = pd.DataFrame(
        {
            "stock_code": ordered["stock_code"].astype(str),
            "_year": year.fillna(-2.0),
            "_previous_activation": pd.to_datetime(ordered["activation_date"]),
            "_previous_basdt": ordered["basDt"].astype(str),
            "_previous_order": np.arange(len(ordered)),
            "_previous_statement_type": ordered["fundamental_statement_type"],
            "_previous_equity": ordered["fundamental_total_equity"],
        }
    ).sort_values(
        ["_previous_activation", "_previous_basdt", "_previous_order"], kind="mergesort"
    )
    matched = pd.merge_asof(
        left,
        right,
        left_on="activation_date",
        right_on="_previous_activation",
        by=["stock_code", "_year"],
        direction="backward",
        allow_exact_matches=True,
    ).sort_values("_row")
    previous_type = matched["_previous_statement_type"].to_numpy()
    previous_equity = matched["_previous_equity"].to_numpy(dtype="float64")
    found = matched["_previous_activation"].notna().to_numpy()
    same_statement_type = found & (
        ordered["fundamental_statement_type"].to_numpy() == previous_type
    )
    valid = same_statement_type & ~np.isnan(previous_equity)
    ordered["fundamental_beginning_total_equity"] = np.where(valid, previous_equity, np.nan)

    keys = ordered["stock_code"].astype(str) + "|" + year.astype(str)
    previous_keys = ordered["stock_code"].astype(str) + "|" + (year - 1.0).astype(str)
    previous_year_exists = previous_keys.isin(set(keys)).to_numpy()
    earlier_year_exists = (
        ordered.groupby("stock_code")["fundamental_financial_year"].transform("min") < year
    ).to_numpy()
    diagnostics = {
        "valid_rows": int(valid.sum()),
        "missing_rows": int((~valid).sum()),
        "year_gap_rows": int((earlier_year_exists & ~previous_year_exists).sum()),
        "statement_type_mismatch_rows": int((found & ~same_statement_type).sum()),
        "previous_filing_not_yet_available_rows": int(
            (previous_year_exists & ~found).sum()
        ),
        "missing_previous_equity_rows": int(
            (same_statement_type & np.isnan(previous_equity)).sum()
        ),
    }
    return ordered, diagnostics


def _normalize_xbrl_values(frame: pd.DataFrame) -> pd.DataFrame:
    required = {"rcept_no", "statement", "status", *XBRL_ITEM_COLUMNS}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"XBRL value cache is missing columns: {sorted(missing)}")
    values = frame[["rcept_no", "statement", "status", *XBRL_ITEM_COLUMNS]].copy()
    for column in ("rcept_no", "statement", "status"):
        values[column] = values[column].fillna("").astype(str).str.strip()
    values = values[values["status"].eq("ok") & values["statement"].isin({"110", "120"})]
    for column in XBRL_ITEM_COLUMNS:
        numbers = pd.to_numeric(values[column], errors="coerce").astype("float64")
        if column in ZERO_AS_MISSING_COLUMNS:
            numbers = numbers.mask(numbers.eq(0.0))
        values[column] = numbers
    duplicated = values.duplicated(["rcept_no", "statement"], keep=False)
    if bool(duplicated.any()):
        raise ValueError("XBRL value cache has duplicate (rcept_no, statement) rows")
    return values.drop(columns="status")


def _versioned_statement_events(
    statements: pd.DataFrame,
    disclosures: pd.DataFrame,
    xbrl_values: pd.DataFrame,
) -> tuple[pd.DataFrame, dict[str, object]]:
    """One event per annual filing version of each statement period.

    The final filing carries the summary values (corrected values); an item
    the summary lacks is taken from the final filing's XBRL when available.
    Earlier filings (original and intermediate corrections) carry only their
    own XBRL values for the same statement type; an earlier filing without
    such XBRL is dropped, so that period stays unavailable until the next
    usable filing as before. Items missing from an earlier filing's XBRL stay
    missing rather than borrowing the corrected value.
    """
    versions = annual_filing_versions(disclosures)
    merged = statements.merge(
        versions[["corp_code", "period_ym", "rcept_dt", "rcept_no", "report_nm", "version", "is_final"]],
        on=["corp_code", "period_ym"],
        how="left",
        validate="many_to_many",
    )
    has_filing = merged["rcept_no"].notna()
    xbrl = _normalize_xbrl_values(xbrl_values).rename(
        columns={column: f"_xbrl_{column}" for column in XBRL_ITEM_COLUMNS}
    )
    merged = merged.merge(
        xbrl.rename(columns={"statement": "_xbrl_statement"}),
        left_on=["rcept_no", "fnclDcd"],
        right_on=["rcept_no", "_xbrl_statement"],
        how="left",
        validate="many_to_one",
    )
    has_xbrl = merged["_xbrl_statement"].notna()
    is_final = merged["is_final"].eq(True)
    earlier = has_filing & ~is_final
    filled_counts: dict[str, int] = {}
    for column in XBRL_ITEM_COLUMNS:
        xbrl_column = f"_xbrl_{column}"
        fill = is_final & merged[column].isna() & merged[xbrl_column].notna()
        filled_counts[column] = int(fill.sum())
        merged[column] = merged[column].where(~fill, merged[xbrl_column])
        merged[column] = merged[column].where(~earlier, merged[xbrl_column])
    # Items the XBRL parser does not read stay missing on earlier versions.
    for column in RAW_VALUE_COLUMNS:
        if column not in XBRL_ITEM_COLUMNS:
            merged[column] = merged[column].where(~earlier)
    keep = ~has_filing | is_final | (earlier & has_xbrl)
    diagnostics = {
        "rule": (
            "each annual filing version from the next trading day: earlier "
            "versions use their own XBRL values, the final version uses the "
            "summary with missing items filled from its XBRL"
        ),
        "earlier_version_rows": int(earlier.sum()),
        "earlier_version_rows_used": int((earlier & has_xbrl).sum()),
        "earlier_version_rows_without_xbrl": int((earlier & ~has_xbrl).sum()),
        "final_rows": int(is_final.sum()),
        "final_items_filled_from_xbrl": filled_counts,
    }
    events = merged[keep].drop(
        columns=["_xbrl_statement", *[f"_xbrl_{column}" for column in XBRL_ITEM_COLUMNS]]
    )
    return events.reset_index(drop=True), diagnostics


# Unit-scale correction (DATA-027, --fix-unit-scale).
UNIT_SCALE_BALANCE_ITEMS = (
    "fundamental_total_assets",
    "fundamental_total_liabilities",
    "fundamental_total_equity",
)
UNIT_SCALE_BALANCE_COLUMNS = (*UNIT_SCALE_BALANCE_ITEMS, "fundamental_capital_stock")


def _annual_comparatives(
    xbrl_values: pd.DataFrame | None, quarterly_values: pd.DataFrame | None
) -> pd.DataFrame:
    """Comparative column (previous fiscal year) of each annual filing and statement.

    Columns: rcept_no, statement, prior_end and {item}_prior for the balance-sheet
    and flow items. Earlier filing versions come from their XBRL
    (fundamental_xbrl_values.parquet); final filings from fnlttMultiAcnt annual rows
    (fundamental_quarterly_values.parquet). XBRL wins when both have a filing.
    """
    items = (*UNIT_SCALE_BALANCE_ITEMS, *FLOW_VALUE_COLUMNS)
    columns = ["rcept_no", "statement", "prior_end", *[f"{item}_prior" for item in items]]
    parts = []
    if xbrl_values is not None and "prior_end" in xbrl_values.columns:
        xbrl = xbrl_values[xbrl_values["status"].astype(str).eq("ok")]
        parts.append(xbrl.reindex(columns=columns))
    if quarterly_values is not None:
        annual = quarterly_values[
            quarterly_values["source"].eq("multi_acnt")
            & quarterly_values["status"].eq("ok")
            & quarterly_values["reprt_code"].eq("11011")
        ].rename(
            columns={
                "prior_balance_date": "prior_end",
                **{f"{item}_prior_ytd": f"{item}_prior" for item in FLOW_VALUE_COLUMNS},
            }
        )
        parts.append(annual.reindex(columns=columns))
    if not parts:
        return pd.DataFrame(columns=columns)
    frame = pd.concat(parts, ignore_index=True)
    for column in ("rcept_no", "statement", "prior_end"):
        frame[column] = frame[column].fillna("").astype(str).str.strip()
    frame = frame[frame["statement"].isin({"110", "120"}) & frame["rcept_no"].astype(bool)]
    return frame.drop_duplicates(["rcept_no", "statement"], keep="first").reset_index(drop=True)


def _fix_unit_scale(
    events: pd.DataFrame, comparatives: pd.DataFrame
) -> tuple[pd.DataFrame, dict[str, object]]:
    """Divide filings printed 1,000x or 1,000,000x too large back to won (DATA-027).

    For every event (annual filing version), the filing's comparative column for the
    previous fiscal year is compared with that year's values as known when the event
    activates: the latest previous-year event already activated, after its own
    correction. Fiscal years are processed in order so corrected values become the
    reference for the next year. Balance-sheet items (with capital stock) and flow
    items are compared separately, and one factor is applied to the whole filing
    (dart_xbrl.filing_unit_factor); only scaled-up filings are divided.
    """
    ordered = events.copy().reset_index(drop=True)
    year = pd.to_numeric(ordered["fundamental_financial_year"], errors="coerce")
    activation = pd.to_datetime(ordered["activation_date"])
    # A year reported in another currency is not a reference: a KRW/USD rate near 1,000
    # would look like a unit error (DATA-029).
    currency = _reporting_currency(ordered).to_numpy()
    groups = {
        "balance": (UNIT_SCALE_BALANCE_ITEMS, UNIT_SCALE_BALANCE_COLUMNS),
        "flow": (FLOW_VALUE_COLUMNS, FLOW_VALUE_COLUMNS),
    }
    counts = {"checked": 0, "no_reference": 0, "no_comparative": 0, "period_mismatch": 0, "cross_statement": 0}
    corrected: list[dict[str, object]] = []
    filing_factors: dict[str, float] = {}
    for current_year in sorted(year.dropna().unique()):
        rows = np.flatnonzero(year.eq(current_year).to_numpy())
        previous = np.flatnonzero(year.eq(current_year - 1).to_numpy())
        left = pd.DataFrame(
            {
                "_row": rows,
                "stock_code": ordered["stock_code"].to_numpy()[rows],
                "_currency": currency[rows],
                "_activation": activation.to_numpy()[rows],
            }
        ).sort_values(["_activation", "_row"], kind="mergesort")
        right = pd.DataFrame(
            {
                "stock_code": ordered["stock_code"].to_numpy()[previous],
                "_currency": currency[previous],
                "_ref_activation": activation.to_numpy()[previous],
                "_ref_basdt": ordered["basDt"].astype(str).to_numpy()[previous],
                "_ref_order": previous,
                "_ref_type": ordered["fundamental_statement_type"].to_numpy()[previous],
                **{
                    f"_ref_{item}": ordered[item].to_numpy(dtype="float64")[previous]
                    for item in (*UNIT_SCALE_BALANCE_ITEMS, *FLOW_VALUE_COLUMNS)
                },
            }
        ).sort_values(["_ref_activation", "_ref_basdt", "_ref_order"], kind="mergesort")
        matched = pd.merge_asof(
            left,
            right,
            left_on="_activation",
            right_on="_ref_activation",
            by=["stock_code", "_currency"],
            direction="backward",
            allow_exact_matches=True,
        ).sort_values("_row")
        found = matched["_ref_activation"].notna().to_numpy()
        matched["rcept_no"] = ordered["rcept_no"].astype(str).to_numpy()[matched["_row"].to_numpy()]

        def statement_code(values: pd.Series) -> pd.Series:
            return pd.to_numeric(values, errors="coerce").fillna(0).astype(int).astype(str)

        # The comparative of the reference's statement type; when the filing has none (the
        # company moved between consolidated and separate statements), its own type.
        # A 1,000x / 1,000,000x match within 10% does not happen by chance between the two.
        own_type = statement_code(
            pd.Series(ordered["fundamental_statement_type"].to_numpy()[matched["_row"].to_numpy()])
        )
        comparative_columns = [column for column in comparatives.columns if column not in ("rcept_no", "statement")]
        same_type = matched.assign(statement=statement_code(matched["_ref_type"])).merge(
            comparatives, on=["rcept_no", "statement"], how="left"
        )
        other_type = matched.assign(statement=own_type.to_numpy()).merge(
            comparatives, on=["rcept_no", "statement"], how="left"
        )
        cross = same_type["prior_end"].isna() & other_type["prior_end"].notna()
        same_type.loc[cross, comparative_columns] = other_type.loc[cross, comparative_columns]
        counts["cross_statement"] += int((cross & found).sum())
        matched = same_type
        has_comparative = matched["prior_end"].notna().to_numpy()
        same_period = has_comparative & matched["prior_end"].eq(matched["_ref_basdt"]).to_numpy()
        usable = found & same_period
        counts["no_reference"] += int((~found).sum())
        counts["no_comparative"] += int((found & ~has_comparative).sum())
        counts["period_mismatch"] += int((found & has_comparative & ~same_period).sum())
        counts["checked"] += int(usable.sum())
        if not usable.any():
            continue
        target_rows = matched["_row"].to_numpy()
        detected: dict[str, np.ndarray] = {}
        comparable: dict[str, np.ndarray] = {}
        for name, (items, _) in groups.items():
            comparative = matched[[f"{item}_prior" for item in items]].to_numpy(dtype="float64")
            reference = matched[[f"_ref_{item}" for item in items]].to_numpy(dtype="float64")
            detected[name] = np.where(usable, unit_scale_factors(comparative, reference), 1.0)
            comparable[name] = usable & unit_scale_comparable(comparative, reference)
        # One factor per filing: the balance sheet decides; flows follow it (DATA-027).
        factor = filing_unit_factor(detected["balance"], comparable["balance"], detected["flow"])
        scaled = factor != 1.0
        decided = comparable["balance"] | comparable["flow"]
        filing_factors.update(zip(ordered["rcept_no"].astype(str).to_numpy()[target_rows[decided]], factor[decided].tolist()))
        for _, columns in groups.values():
            for column in columns:
                position = ordered.columns.get_loc(column)
                ordered.iloc[target_rows[scaled], position] = (
                    ordered.iloc[target_rows[scaled], position].to_numpy(dtype="float64") / factor[scaled]
                )
        for index in np.flatnonzero(scaled | (detected["flow"] != 1.0)):
            row = target_rows[index]
            corrected.append(
                {
                    "stock_code": str(ordered.at[row, "stock_code"]),
                    "basDt": str(ordered.at[row, "basDt"]),
                    "rcept_no": str(ordered.at[row, "rcept_no"]),
                    "factor": float(factor[index]),
                    "balance_factor": float(detected["balance"][index]),
                    "flow_factor": float(detected["flow"][index]),
                }
            )
    diagnostics = {
        "rule": (
            "a filing whose comparative column is 1,000x or 1,000,000x (median of items, "
            "+/-10%, at least 2 items) the previous fiscal year known at activation is "
            "divided by that factor; one factor per filing: the balance-sheet finding, the "
            "flow finding only when the balance sheet cannot be compared (factor = applied, "
            "balance_factor / flow_factor = found)"
        ),
        **counts,
        "corrected_rows": int(sum(item["factor"] != 1.0 for item in corrected)),
        "flagged_rows": len(corrected),
        "corrected": corrected,
        # Popped by main (not written to the report): the factor of every filing the check
        # could decide, 1.0 included, for the annual reports of the quarterly events.
        "_filing_factors": filing_factors,
    }
    return ordered, diagnostics


def _build_fundamental_events(
    corp_map: pd.DataFrame,
    disclosures: pd.DataFrame,
    summary: pd.DataFrame,
    market_columns: pd.Index,
    xbrl_values: pd.DataFrame | None = None,
    comparatives: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, object]]:
    required_map = {"stock_code", "corp_code", "jurir_no"}
    missing_map = required_map - set(corp_map.columns)
    if missing_map:
        raise ValueError(f"Corporate map is missing columns: {sorted(missing_map)}")
    mapping = corp_map.copy()
    mapping["stock_code"] = mapping["stock_code"].map(_normalize_code)
    mapping = mapping[
        mapping["stock_code"].isin(market_columns)
        & mapping["jurir_no"].astype(str).str.strip().ne("")
    ].copy()
    mapping = mapping.drop_duplicates("stock_code", keep="last")

    statements = _select_financial_statements(summary)
    statements = statements.merge(
        mapping[["stock_code", "corp_code", "jurir_no"]],
        left_on="crno",
        right_on="jurir_no",
        how="inner",
        validate="many_to_one",
    )
    statements, sub_annual_diagnostics = _mask_sub_annual_statements(statements, disclosures)
    version_diagnostics: dict[str, object] | None = None
    if xbrl_values is None:
        final_reports = _select_final_annual_disclosures(disclosures)
        events = statements.merge(
            final_reports,
            on=["corp_code", "period_ym"],
            how="left",
            validate="many_to_one",
        )
    else:
        events, version_diagnostics = _versioned_statement_events(
            statements, disclosures, xbrl_values
        )
    unmatched = events[events["rcept_dt"].isna() | events["rcept_dt"].eq("")].copy()
    events = events[events["rcept_dt"].notna() & events["rcept_dt"].ne("")].copy()
    events["report_date"] = pd.to_datetime(
        events["rcept_dt"], format="%Y%m%d", errors="coerce"
    )
    events = events.dropna(subset=["report_date"])
    # OpenDART provides the filing date but not a reliable market-time timestamp.
    events["activation_date"] = events["report_date"] + pd.Timedelta(days=1)
    unit_scale_diagnostics: dict[str, object] | None = None
    if comparatives is not None:
        events, unit_scale_diagnostics = _fix_unit_scale(events, comparatives)
    events["fundamental_operating_margin"] = _safe_ratio(
        events["fundamental_operating_profit"],
        events["fundamental_revenue"],
        positive=False,
    )
    events["fundamental_net_margin"] = _safe_ratio(
        events["fundamental_net_income"],
        events["fundamental_revenue"],
        positive=False,
    )
    events["fundamental_roe"] = _safe_ratio(
        events["fundamental_net_income"],
        events["fundamental_total_equity"],
        positive=True,
    )
    events["fundamental_roa"] = _safe_ratio(
        events["fundamental_net_income"],
        events["fundamental_total_assets"],
        positive=True,
    )
    events["fundamental_debt_to_equity"] = _safe_ratio(
        events["fundamental_total_liabilities"],
        events["fundamental_total_equity"],
        positive=True,
    )
    currency = _reporting_currency(events)
    foreign = currency.ne(REPORTING_CURRENCY)
    events.loc[foreign, list(RAW_VALUE_COLUMNS)] = np.nan
    # After the foreign amounts are removed, so the year after a foreign-currency year has no
    # beginning equity either.
    events, beginning_equity_diagnostics = _attach_beginning_total_equity(events)
    events.loc[foreign.to_numpy(), "fundamental_beginning_total_equity"] = np.nan
    events["fundamental_available"] = 1.0
    events = events.sort_values(
        ["activation_date", "stock_code", "basDt", "rcept_dt", "rcept_no"]
    ).drop_duplicates(["activation_date", "stock_code"], keep="last")

    diagnostics = {
        "mapped_common_share_codes": int(mapping["stock_code"].nunique()),
        "selected_statement_rows": int(len(statements)),
        "matched_event_rows": int(len(events)),
        "unmatched_statement_rows": int(len(unmatched)),
        "unmatched_examples": unmatched[
            ["stock_code", "corp_code", "bizYear", "basDt", "period_ym"]
        ].head(30).to_dict("records"),
        "consolidated_rows": int(events["fnclDcd"].eq("110").sum()),
        "separate_fallback_rows": int(events["fnclDcd"].eq("120").sum()),
        "beginning_total_equity": beginning_equity_diagnostics,
        "sub_annual_periods": sub_annual_diagnostics,
        "non_krw_amount_rows": {
            str(code): int(count) for code, count in currency[foreign].value_counts().sort_index().items()
        },
    }
    if version_diagnostics is not None:
        diagnostics["filing_versions"] = version_diagnostics
    if unit_scale_diagnostics is not None:
        diagnostics["unit_scale"] = unit_scale_diagnostics
    return events, diagnostics


def _drop_superseded_periods(events: pd.DataFrame, period_column: str) -> pd.DataFrame:
    """Drop events whose fiscal period is older than one already activated.

    A late correction of an old fiscal year must not replace a newer fiscal
    year that the market already knew. Events activating on the same day are
    all kept here; the caller keeps the newest period of that day.
    """
    period = events[period_column]
    if not pd.api.types.is_datetime64_any_dtype(period):
        period = pd.to_numeric(period, errors="coerce")
    ordered = events.assign(_period_key=period).sort_values(
        ["stock_code", "activation_date", "_period_key"], kind="mergesort"
    )
    previous_max = ordered.groupby("stock_code", sort=False)["_period_key"].transform(
        lambda values: values.cummax().shift()
    )
    keep = previous_max.isna() | ordered["_period_key"].ge(previous_max)
    return ordered[keep].drop(columns="_period_key")


def _event_to_wide(
    events: pd.DataFrame,
    *,
    value_column: str,
    index: pd.DatetimeIndex,
    columns: pd.Index,
    dtype: str = "float32",
    keep_missing: bool = False,
    period_column: str | None = None,
) -> pd.DataFrame:
    """Forward-fill event values onto the calendar.

    keep_missing: a missing value in a newer event clears the older value
        instead of letting it persist.
    period_column: ignore events for a fiscal period older than one already
        activated (see _drop_superseded_periods).
    """
    if keep_missing or period_column is not None:
        rows = _latest_event_rows(events, index, columns, period_column, None if keep_missing else value_column)
        return _values_of_rows(events, value_column, rows, index=index, columns=columns, dtype=dtype)
    selected = events[["activation_date", "stock_code", value_column]].dropna(
        subset=[value_column]
    )
    if selected.empty:
        return pd.DataFrame(np.nan, index=index, columns=columns, dtype=dtype)
    event_frame = selected.pivot_table(
        index="activation_date",
        columns="stock_code",
        values=value_column,
        aggfunc="last",
    ).sort_index()
    combined_index = index.union(pd.DatetimeIndex(event_frame.index)).sort_values()
    wide = event_frame.reindex(combined_index).ffill().reindex(index=index, columns=columns)
    return wide.astype(dtype)


def _latest_event_rows(
    events: pd.DataFrame,
    index: pd.DatetimeIndex,
    columns: pd.Index,
    period_column: str | None,
    required_column: str | None = None,
) -> np.ndarray:
    """Per day and stock: the row number in events of the latest event, -1 before the first.

    period_column: see _event_to_wide. required_column: events without this value are skipped."""
    keys = list(dict.fromkeys(["stock_code", "activation_date", *([period_column] if period_column is not None else [])]))
    extra = [required_column] if required_column is not None and required_column not in keys else []
    selected = events[[*keys, *extra]].assign(_event_row=np.arange(len(events)))
    selected = selected[selected["activation_date"].notna()]
    if period_column is not None:
        selected = _drop_superseded_periods(selected, period_column)
    if required_column is not None:
        selected = selected.dropna(subset=[required_column])
    if selected.empty:
        return np.full((len(index), len(columns)), -1, dtype="int32")
    # One event per stock and day: the newest period (stable order otherwise).
    selected = selected.sort_values(keys, kind="mergesort").drop_duplicates(
        ["activation_date", "stock_code"], keep="last"
    )
    rows = selected.pivot(index="activation_date", columns="stock_code", values="_event_row").sort_index()
    combined_index = index.union(pd.DatetimeIndex(rows.index)).sort_values()
    rows = rows.astype("float64").reindex(combined_index).ffill().reindex(index=index, columns=columns)
    return rows.fillna(-1).to_numpy(dtype="int32")


def _values_of_rows(
    events: pd.DataFrame, value_column: str, rows: np.ndarray, *, index: pd.DatetimeIndex, columns: pd.Index, dtype: str
) -> pd.DataFrame:
    """The value of each cell's event; a missing value in the latest event stays missing."""
    values = pd.to_numeric(events[value_column], errors="coerce").to_numpy(dtype="float64")
    # Row -1 (no event yet) reads the added last value.
    return pd.DataFrame(np.append(values, np.nan).astype(dtype)[rows], index=index, columns=columns)


def _cache_used_events(events: pd.DataFrame, period_column: str) -> pd.Series:
    """Events the frames use with keep_missing and period_column (the steps of
    _latest_event_rows): not superseded by a newer period, newest period of the day."""
    selected = events.loc[events["activation_date"].notna(), ["activation_date", "stock_code", period_column]]
    selected = _drop_superseded_periods(selected, period_column)
    selected = selected.sort_values(
        ["stock_code", "activation_date", period_column], kind="mergesort"
    ).drop_duplicates(["activation_date", "stock_code"], keep="last")
    return pd.Series(events.index.isin(selected.index), index=events.index)


def _write_event_tables(out_dir: Path, tables: dict[str, pd.DataFrame | None]) -> dict[str, int]:
    """Write the filing-level event tables; a table not built in this run is removed so an old
    file is not mistaken for the current one."""
    event_dir = out_dir / EVENT_TABLE_DIR
    event_dir.mkdir(parents=True, exist_ok=True)
    rows: dict[str, int] = {}
    for name in EVENT_TABLE_COLUMNS:
        path = event_dir / f"{name}.parquet"
        table = tables.get(name)
        if table is None:
            if path.exists():
                path.unlink()
            continue
        table.reset_index(drop=True).to_parquet(path)
        rows[name] = len(table)
        print(f"wrote: {path}")
    return rows


def _remove_old_fact_frames(out_dir: Path, fact_columns: list[str]) -> list[Path]:
    """Delete fact-item frames not built this run (items dropped from --fact-items), so they
    are not read as current."""
    removed = []
    for path in sorted(out_dir.glob(f"{FACT_COLUMN_PREFIX}*.parquet")):
        if path.stem not in fact_columns:
            path.unlink()
            removed.append(path)
            print(f"removed: {path}")
    return removed


def _event_table(events: pd.DataFrame, name: str, extra: list[str] | None = None) -> pd.DataFrame:
    columns = [column for column in [*EVENT_TABLE_COLUMNS[name], *(extra or [])] if column in events.columns]
    return events[columns].copy()


def _common_share_flag(
    corp_map: pd.DataFrame,
    *,
    index: pd.DatetimeIndex,
    columns: pd.Index,
) -> pd.DataFrame:
    common_codes = set(corp_map["stock_code"].map(_normalize_code)) & set(columns)
    values = np.zeros((len(index), len(columns)), dtype="float32")
    positions = [position for position, code in enumerate(columns) if code in common_codes]
    if positions:
        values[:, positions] = 1.0
    return pd.DataFrame(values, index=index, columns=columns)


def _write_report(
    *,
    out_dir: Path,
    raw_dir: Path,
    source_cache_dir: Path,
    index: pd.DatetimeIndex,
    columns: pd.Index,
    events: pd.DataFrame,
    diagnostics: dict[str, object],
    frame_stats: dict[str, dict[str, int]],
    stock_issuance_diagnostics: dict[str, object] | None = None,
    dividend_diagnostics: dict[str, object] | None = None,
) -> None:
    report = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        # Rebuild with the same options after a price update (see DATA-009).
        "build_args": list(sys.argv[1:]),
        "raw_dir": str(raw_dir),
        "source_cache_dir": str(source_cache_dir),
        "out_dir": str(out_dir),
        "availability_rule": (
            (
                "every annual filing version from the next trading day (earlier "
                "versions from their own XBRL, the final version from the summary); "
                if "filing_versions" in diagnostics
                else "final annual filing value from the next trading day; "
            )
            + "an exact 0 in non-revenue items is missing; a missing value in the "
            "latest fiscal year stays missing; corrections of an older fiscal "
            "year do not replace an already activated newer fiscal year"
        ),
        "zero_as_missing_columns": sorted(ZERO_AS_MISSING_COLUMNS),
        "calendar_start": index.min().date().isoformat(),
        "calendar_end": index.max().date().isoformat(),
        "calendar_rows": int(len(index)),
        "market_columns": int(len(columns)),
        "event_start": (
            events["activation_date"].min().date().isoformat() if not events.empty else None
        ),
        "event_end": (
            events["activation_date"].max().date().isoformat() if not events.empty else None
        ),
        **diagnostics,
        "frames": frame_stats,
    }
    if stock_issuance_diagnostics is not None:
        report["stock_issuance_availability_rule"] = (
            "exact issued-share match at statement date; available from the "
            "first trading day after the filing receipt date; latest fiscal-"
            "year net share supply compares consecutive annual filings using "
            "split-adjusted outstanding shares"
        )
        report["stock_issuance"] = stock_issuance_diagnostics
    if dividend_diagnostics is not None:
        report["dividend_availability_rule"] = (
            "positive common-share DPS multiplied by issued shares at the "
            "dividend record date enters the trailing 12-calendar-month "
            "amount proxy on the day after the cash payment date; the latest "
            "fiscal-year proxy replaces the prior fiscal year after both the "
            "annual filing and every positive cash payment are available"
        )
        report["stock_dividends"] = dividend_diagnostics
    (out_dir / REPORT_FILE).write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )


def _source_time_problems(times: dict[str, str], sources: list[str]) -> list[str]:
    """Sources older than the disclosure list, or a summary newer than it, beyond
    SOURCE_TIME_TOLERANCE."""
    listed = times.get("disclosures")
    if not listed:
        return ["disclosures: no download time"]
    listed_at = pd.Timestamp(listed)
    problems = []
    for source in sources:
        value = times.get(source)
        if not value:
            problems.append(f"{source}: no download time")
            continue
        at = pd.Timestamp(value)
        if at < listed_at - SOURCE_TIME_TOLERANCE:
            problems.append(f"{source} {value} is older than the disclosure list {listed}")
        elif source == "summary" and at > listed_at + SOURCE_TIME_TOLERANCE:
            problems.append(f"{source} {value} is newer than the disclosure list {listed}")
    return problems


def _check_source_times(raw_dir: Path, args: argparse.Namespace) -> dict[str, object]:
    path = raw_dir / DOWNLOAD_REPORT_FILE
    report = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    times = dict(report.get(SOURCE_REFRESH_KEY) or {})
    sources = ["summary"]
    if args.use_xbrl_versions:
        sources.append("xbrl_versions")
    if args.include_stock_issuance:
        sources.append("stock_issuance")
    if args.include_dividends:
        sources.append("stock_dividends")
    if args.include_quarterly:
        sources.append("quarterly")
    problems = _source_time_problems(times, sources)
    if problems and not args.allow_source_time_mismatch:
        raise ValueError(
            "Raw sources were not downloaded together with the disclosure list: "
            + "; ".join(problems)
            + ". Run update_kr_stock_fundamentals.py with the same --include-* options "
            "(or pass --allow-source-time-mismatch)."
        )
    for problem in problems:
        print(f"warning: {problem}")
    return {"times": {source: times.get(source) for source in ["disclosures", *sources]},
            "problems": problems}


class FrameWriter:
    """Writes the daily frames of one build and keeps the size of each for the report."""

    def __init__(self, out_dir: Path, index: pd.DatetimeIndex, columns: pd.Index) -> None:
        self.out_dir = out_dir
        self.index = index
        self.columns = columns
        self.stats: dict[str, dict[str, int]] = {}
        self._latest: tuple[pd.DataFrame, str, np.ndarray] | None = None

    def save(self, name: str, frame: pd.DataFrame) -> None:
        path = self.out_dir / f"{name}.parquet"
        frame.to_parquet(path)
        self.stats[name] = {
            "rows": int(frame.shape[0]),
            "columns": int(frame.shape[1]),
            "non_null": int(frame.notna().sum().sum()),
        }
        print(f"wrote: {path}")

    def wide(self, events: pd.DataFrame, value_column: str, **options) -> pd.DataFrame:
        return _event_to_wide(events, value_column=value_column, index=self.index, columns=self.columns, **options)

    def latest(self, events: pd.DataFrame, value_column: str, *, period_column: str, dtype: str = "float32") -> pd.DataFrame:
        """wide() with keep_missing=True. Which event is the latest does not depend on the value column,
        so frames made one after another from the same events find it once."""
        if self._latest is None or self._latest[0] is not events or self._latest[1] != period_column:
            self._latest = None  # Free the old rows before the new ones are made.
            self._latest = (events, period_column, _latest_event_rows(events, self.index, self.columns, period_column))
        return _values_of_rows(
            events, value_column, self._latest[2], index=self.index, columns=self.columns, dtype=dtype)


def _read_cache_frame(source_cache_dir: Path, name: str) -> pd.DataFrame:
    frame = pd.read_parquet(_required_path(source_cache_dir / f"{name}.parquet"))
    frame.index = pd.to_datetime(frame.index).normalize()
    frame.columns = [_normalize_code(column) for column in frame.columns]
    return frame


def _load_comparatives(raw_dir: Path, xbrl_values: pd.DataFrame | None) -> pd.DataFrame:
    """Prior-year values of later filings, the reference for the unit-scale fix."""
    if xbrl_values is None:
        raise ValueError("--fix-unit-scale needs --use-xbrl-versions")
    if "prior_end" not in xbrl_values.columns:
        raise ValueError(
            f"{XBRL_VALUES_FILE} has no prior columns; re-parse it with "
            "update_kr_stock_fundamentals.py --xbrl-versions-only --reparse-xbrl"
        )
    return _annual_comparatives(
        xbrl_values, pd.read_parquet(_required_path(raw_dir / QUARTERLY_VALUES_FILE))
    )


def _annual_fact_values(
    events: pd.DataFrame, disclosures: pd.DataFrame, facts_dir: Path, fact_items: dict[str, str]
) -> tuple[pd.DataFrame, dict[str, object]]:
    """The --fact-items values of each annual event."""
    if not events.index.is_unique:
        raise RuntimeError("annual events need a unique index to attach fact items")
    facts = load_annual_facts(facts_dir, fact_tags_needed(fact_items))
    aggregated, short = _sub_annual_flags(events["corp_code"], events["basDt"], disclosures)
    split_rows = prior_xbrl_rows = calc_pairs = equity_split_rows = total_rows = None
    if {OWNERS_EQUITY_TAG, OWNERS_NET_INCOME_TAG} & set(fact_items.values()):
        total_rows = load_total_rows(facts_dir)
    if OWNERS_EQUITY_TAG in fact_items.values():
        equity_split_rows = load_annual_split_rows(facts_dir, sheets=EQUITY_SPLIT_SHEETS)
    if OWNERS_NET_INCOME_TAG in fact_items.values():
        split_rows = load_annual_split_rows(facts_dir)
        prior_xbrl_rows = load_annual_xbrl_rows(facts_dir, set(split_rows["tag"]))
        calc_pairs = load_annual_calc_pairs(facts_dir)
    values, diagnostics = attach_annual_facts(
        events,
        facts,
        fact_items,
        flow_mask=aggregated | short,
        foreign=_reporting_currency(events).ne(REPORTING_CURRENCY).to_numpy(),
        split_rows=split_rows,
        prior_xbrl_rows=prior_xbrl_rows,
        calc_pairs=calc_pairs,
        equity_split_rows=equity_split_rows,
        filing_versions=annual_filing_versions(disclosures),
        total_rows=total_rows,
    )
    diagnostics["facts_dir"] = str(facts_dir)
    return values, diagnostics


def share_count_frame(writer: FrameWriter, events: pd.DataFrame, value_column: str, dtype: str) -> pd.DataFrame:
    """Daily share-count values. A late correction of an older statement date does not replace a newer
    one already known (Hyundai Motor's 2022 report corrected on 2024-03-14 replaced its 2023 counts until
    2025-03-12 before this)."""
    return writer.wide(events, value_column, dtype=dtype, period_column="statement_date")


def _write_stock_issuance_frames(
    writer: FrameWriter,
    source_cache_dir: Path,
    stock_issuance_events: pd.DataFrame,
    preferred_issuance_events: pd.DataFrame,
    annual_events: pd.DataFrame,
) -> dict[str, object]:
    """Share counts, outstanding market cap and net share supply. Returns the net-supply diagnostics."""
    index, columns = writer.index, writer.columns
    available_column = "fundamental_outstanding_share_available"
    outstanding_available = share_count_frame(writer, stock_issuance_events, available_column, "float32")
    writer.save(available_column, outstanding_available)

    dependent_columns = {
        "fundamental_treasury_shares",
        "fundamental_outstanding_shares",
        "fundamental_treasury_share_ratio",
        "fundamental_outstanding_share_ratio",
    }
    outstanding_ratio: pd.DataFrame | None = None
    for value_column, dtype in STOCK_ISSUANCE_EVENT_COLUMNS.items():
        if value_column == available_column:
            continue
        frame = share_count_frame(writer, stock_issuance_events, value_column, dtype)
        if value_column in dependent_columns:
            frame = frame.where(outstanding_available.eq(1.0))
        writer.save(value_column, frame)
        if value_column == "fundamental_outstanding_share_ratio":
            outstanding_ratio = frame
    if outstanding_ratio is None:
        raise RuntimeError("Outstanding-share ratio frame was not generated")

    market_cap = _read_cache_frame(source_cache_dir, "market_cap").reindex(index=index, columns=columns)
    common_outstanding_market_cap = market_cap.mul(outstanding_ratio.astype("float64"))
    writer.save("fundamental_outstanding_market_cap", common_outstanding_market_cap)
    # Owners' equity and net income cover preferred shareholders too, so value ratios divide by
    # the company's common and preferred shares net of treasury (BM/EP). A newer filing that does
    # not support the ratio clears the older one, as for common shares.
    preferred_ratio = share_count_frame(writer, preferred_issuance_events, "preferred_outstanding_share_ratio", "float64")
    preferred_ratio = preferred_ratio.where(
        share_count_frame(writer, preferred_issuance_events, "preferred_outstanding_share_available", "float32").eq(1.0))
    writer.save("fundamental_preferred_outstanding_share_ratio", preferred_ratio)
    company, known = company_outstanding_market_cap(common_outstanding_market_cap, market_cap, preferred_ratio)
    writer.save("fundamental_company_outstanding_market_cap", company)
    writer.save("fundamental_company_preferred_treasury_known", known.astype("float32"))

    trade_price = _read_cache_frame(source_cache_dir, "trade_price").reindex(index=index, columns=columns)
    split_adjusted_issued_shares = (
        market_cap.div(trade_price.where(trade_price.gt(0.0)))
        .replace([np.inf, -np.inf], np.nan)
        .astype("float32")
    )
    change, available, diagnostics = _build_latest_fy_net_share_supply_frames(
        annual_events=annual_events,
        stock_issuance_events=stock_issuance_events,
        split_adjusted_issued_shares=split_adjusted_issued_shares,
        index=index,
        columns=columns,
    )
    writer.save("fundamental_net_share_supply_latest_fy_change", change)
    writer.save("fundamental_net_share_supply_latest_fy_available", available)
    return diagnostics


def _write_dividend_frames(
    writer: FrameWriter,
    dividend_events: pd.DataFrame,
    payment_rows: pd.DataFrame,
    covered_codes: set[str],
    annual_events: pd.DataFrame,
) -> dict[str, object]:
    """Trailing-year and latest-fiscal-year cash dividends. Returns the latest-year diagnostics."""
    grid = {"covered_codes": covered_codes, "index": writer.index, "columns": writer.columns}
    amount, available = _build_dividend_ttm_frames(events=dividend_events, **grid)
    writer.save("fundamental_cash_dividend_ttm_amount_proxy", amount)
    obsolete_per_share_path = writer.out_dir / "fundamental_cash_dividend_ttm_per_share.parquet"
    if obsolete_per_share_path.exists():
        obsolete_per_share_path.unlink()
        print(f"removed obsolete: {obsolete_per_share_path}")
    writer.save("fundamental_cash_dividend_available", available)

    amount, available, diagnostics = _build_dividend_latest_fy_frames(
        payment_rows=payment_rows, annual_events=annual_events, **grid
    )
    writer.save("fundamental_cash_dividend_latest_fy_amount_proxy", amount)
    writer.save("fundamental_cash_dividend_latest_fy_available", available)
    return diagnostics


def _quarterly_fact_inputs(facts_dir: Path, fact_items: dict[str, str]) -> dict[str, object]:
    """Everything build_quarterly_events needs for the --fact-items columns."""
    inputs: dict[str, object] = {
        "facts": load_annual_facts(facts_dir, fact_tags_needed(fact_items), QUARTERLY_FACT_REPORTS),
        "items": fact_items,
    }
    if {OWNERS_EQUITY_TAG, OWNERS_NET_INCOME_TAG} & set(fact_items.values()):
        inputs["total_rows"] = load_total_rows(facts_dir, QUARTERLY_FACT_REPORTS)
    if OWNERS_NET_INCOME_TAG in fact_items.values():
        inputs["total_rows_prior"] = load_total_rows(facts_dir, QUARTERLY_FACT_REPORTS, "value_prior")
    if OWNERS_EQUITY_TAG in fact_items.values():
        inputs["equity_split_rows"] = load_annual_split_rows(
            facts_dir, QUARTERLY_FACT_REPORTS, sheets=EQUITY_SPLIT_SHEETS
        )
    if OWNERS_NET_INCOME_TAG in fact_items.values():
        for suffix, value_column in (("", "value"), ("_prior", "value_prior")):
            quarterly_split = load_annual_split_rows(facts_dir, QUARTERLY_FACT_REPORTS, value_column)
            inputs.update({
                f"split_rows{suffix}": quarterly_split,
                f"prior_xbrl_rows{suffix}": load_annual_xbrl_rows(
                    facts_dir, set(quarterly_split["tag"]), QUARTERLY_FACT_REPORTS, value_column
                ),
                f"calc_pairs{suffix}": load_annual_calc_pairs(facts_dir, QUARTERLY_FACT_REPORTS, value_column),
            })
    return inputs


def _annual_unit_reference(events: pd.DataFrame, filing_factors: dict) -> dict[str, object]:
    """Corrected annual values as the quarterly balance-sheet reference, and the annual
    factor for annual reports (DATA-032)."""
    return {
        "events": pd.DataFrame({
            "stock_code": events["stock_code"].astype(str).to_numpy(),
            "statement": events["fnclDcd"].astype(str).to_numpy(),
            "currency": _reporting_currency(events).to_numpy(),
            "prior_balance_date": pd.to_datetime(events["basDt"].astype(str), format="%Y%m%d").to_numpy(),
            "activation_date": pd.to_datetime(events["activation_date"]).to_numpy(),
            **{item: events[item].to_numpy(dtype="float64") for item in UNIT_SCALE_BALANCE_ITEMS},
        }),
        "factors": filing_factors,
    }


def _full_year_reports(events: pd.DataFrame, disclosures: pd.DataFrame) -> pd.DataFrame:
    """Annual reports the quarterly source lacks (FY2015 finals and corrections, DATA-034), from
    the annual events. Periods that are not one full fiscal year are left out: the added rows have
    no period start, so the quarterly path would treat them as full years (facts included)."""
    aggregated, short = _sub_annual_flags(events["corp_code"], events["basDt"], disclosures)
    full_year = ~(np.asarray(aggregated) | np.asarray(short))
    return annual_report_rows(events[full_year], _reporting_currency(events)[full_year])


def main() -> int:
    args = parse_args()
    raw_dir = _resolve(args.raw_dir)
    source_times = _check_source_times(raw_dir, args)
    source_cache_dir = _resolve(args.source_cache_dir)
    out_dir = _resolve(args.out_dir) if args.out_dir else source_cache_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Point-in-time events of every source. Nothing is written until all of them are built.
    index, columns = _load_calendar(source_cache_dir, args.start, args.end)
    corp_map, disclosures, summary = _load_raw_frames(raw_dir)
    xbrl_values = pd.read_parquet(_required_path(raw_dir / XBRL_VALUES_FILE)) if args.use_xbrl_versions else None
    comparatives = _load_comparatives(raw_dir, xbrl_values) if args.fix_unit_scale else None
    events, diagnostics = _build_fundamental_events(
        corp_map, disclosures, summary, columns, xbrl_values=xbrl_values, comparatives=comparatives
    )
    if events.empty:
        raise ValueError("No point-in-time fundamental events matched the source-cache universe")
    annual_filing_factors = (diagnostics.get("unit_scale") or {}).pop("_filing_factors", {})
    diagnostics["source_times"] = source_times
    fact_items = parse_fact_items(args.fact_items)
    facts_dir = _resolve(args.facts_dir) if args.facts_dir else raw_dir / FACTS_DIR
    fact_columns: list[str] = []
    if fact_items:
        fact_values, diagnostics["fact_items"] = _annual_fact_values(events, disclosures, facts_dir, fact_items)
        events = events.join(fact_values)
        fact_columns = list(fact_values.columns)
    listing = {"corp_map": corp_map, "raw_dir": raw_dir, "index": index, "market_columns": columns}
    stock_issuance_events: pd.DataFrame | None = None
    stock_issuance_diagnostics: dict[str, object] | None = None
    if args.include_dart_share_counts and not args.include_stock_issuance:
        raise ValueError("--include-dart-share-counts needs --include-stock-issuance")
    if args.include_stock_issuance:
        stock_issuance = _load_stock_issuance(raw_dir)
        share_count_merge = None
        if args.include_dart_share_counts:
            stock_issuance, share_count_merge = merge_share_count_sources(
                stock_issuance, pd.read_parquet(_required_path(raw_dir / SHARE_COUNT_FILE)))
        stock_issuance_events, preferred_issuance_events, stock_issuance_diagnostics = _build_stock_issuance_events(
            stock_issuance=stock_issuance, total_row_fallback=bool(args.include_dart_share_counts), **listing
        )
        if share_count_merge is not None:
            stock_issuance_diagnostics["dart_share_counts"] = share_count_merge
        if stock_issuance_events.empty:
            raise ValueError("No point-in-time stock-issuance events matched the source-cache universe")
    dividend_payment_rows: pd.DataFrame | None = None
    dividend_diagnostics: dict[str, object] | None = None
    if args.include_dividends:
        dividend_events, dividend_payment_rows, dividend_covered_codes, dividend_diagnostics = _build_dividend_events(
            stock_dividends=_load_stock_dividends(raw_dir), **listing
        )
        if not dividend_covered_codes:
            raise ValueError("No stock-dividend source coverage matched the source-cache universe")

    # 2. Daily frames.
    writer = FrameWriter(out_dir, index, columns)
    writer.save("common_share_flag", _common_share_flag(corp_map, index=index, columns=columns))
    if args.include_financial_sector_flag:
        industry_labels = json.loads(
            _required_path(source_cache_dir / "industry_labels.json").read_text(encoding="utf-8")
        )
        financial_flag, diagnostics["financial_sector_flag"] = _financial_sector_flag(
            corp_map, _read_cache_frame(source_cache_dir, "industry_id"), industry_labels, index=index, columns=columns,
            market_code=_read_cache_frame(source_cache_dir, "market_code"),
        )
        writer.save(Path(FINANCIAL_SECTOR_FLAG_FILE).stem, financial_flag)
    value_columns = list(DEFAULT_EVENT_COLUMNS)
    if args.include_absolute:
        value_columns += [*RAW_VALUE_COLUMNS, *DERIVED_ABSOLUTE_EVENT_COLUMNS]
    for value_column in value_columns:
        writer.save(value_column, writer.latest(events, value_column, period_column="basDt"))
    for value_column in fact_columns:
        writer.save(value_column, writer.latest(events, value_column, period_column="basDt", dtype="float64"))
    if stock_issuance_events is not None:
        stock_issuance_diagnostics["latest_fiscal_year"] = _write_stock_issuance_frames(
            writer, source_cache_dir, stock_issuance_events, preferred_issuance_events, events)
    if args.include_dividends:
        dividend_diagnostics["latest_fiscal_year"] = _write_dividend_frames(
            writer, dividend_events, dividend_payment_rows, dividend_covered_codes, events)

    quarterly_fact_columns: list[str] = []
    if args.include_quarterly:
        quarterly_events, diagnostics["quarterly"] = build_quarterly_events(
            pd.read_parquet(_required_path(raw_dir / QUARTERLY_VALUES_FILE)),
            xbrl_values,
            disclosures,
            columns,
            fact_inputs=_quarterly_fact_inputs(facts_dir, fact_items) if fact_items else None,
            annual_unit_reference=(
                _annual_unit_reference(events, annual_filing_factors) if args.fix_unit_scale else None),
            annual_reports=_full_year_reports(events, disclosures),
        )
        quarterly_fact_columns = list(diagnostics["quarterly"].get("fact_items", {}).get("columns", []))
        for value_column in [*QUARTERLY_FRAMES, *quarterly_fact_columns]:
            wide_type = "float64" if value_column in {*FLOAT64_FRAMES, *quarterly_fact_columns} else "float32"
            writer.save(value_column, writer.latest(
                quarterly_events, value_column, period_column="period_end", dtype=wide_type))
    _remove_old_fact_frames(out_dir, [*fact_columns, *quarterly_fact_columns])

    # 3. Event tables and the report.
    annual_table = _event_table(events, "annual", fact_columns)
    annual_table["used_in_cache"] = _cache_used_events(events, "basDt")
    event_tables: dict[str, pd.DataFrame | None] = {
        "annual": annual_table,
        "quarterly": None,
        "shares": None if stock_issuance_events is None else _event_table(stock_issuance_events, "shares"),
        "dividends": None if dividend_payment_rows is None else _event_table(dividend_payment_rows, "dividends"),
    }
    if args.include_quarterly:
        quarterly_table = _event_table(
            quarterly_events,
            "quarterly",
            [
                *(column for column in QUARTERLY_FRAMES if column not in {"fundamental_q_period_end", "fundamental_q_available"}),
                *quarterly_fact_columns,
            ],
        )
        quarterly_table["used_in_cache"] = _cache_used_events(quarterly_events, "period_end")
        event_tables["quarterly"] = quarterly_table
    diagnostics["event_tables"] = _write_event_tables(out_dir, event_tables)

    _write_report(
        out_dir=out_dir,
        raw_dir=raw_dir,
        source_cache_dir=source_cache_dir,
        index=index,
        columns=columns,
        events=events,
        diagnostics=diagnostics,
        frame_stats=writer.stats,
        stock_issuance_diagnostics=stock_issuance_diagnostics,
        dividend_diagnostics=dividend_diagnostics,
    )
    print(f"saved: {out_dir / REPORT_FILE}")
    print("diagnostics:", diagnostics)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
