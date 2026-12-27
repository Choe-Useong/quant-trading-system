"""DART share counts (주식의 총수 현황, stockTotqySttus) of periodic reports.

The data.go.kr stock-issuance source has one row set per business year and only the latest
correction, so a report corrected years later has no point-in-time share count until then
(Kia's 2016-2019 annual reports, corrected in 2021-12). DART serves the same table for the
quarterly, half-year and annual reports; quarterly reports are rarely corrected later, so they
give the counts known at the time. Rows are stored in the data.go.kr row format so the cache
builder applies one set of rules to both sources (see build_kr_stock_fundamental_cache.py).
DART also serves only the latest correction of each report: a refetch after a correction adds
the new receipt and keeps the earlier one, which was the version known before it.
"""
from __future__ import annotations

import re

import pandas as pd

from scripts.kr_stocks.dart_xbrl import (
    ANNUAL_REPORT_CODE,
    HALF_REPORT_CODE,
    Q1_REPORT_CODE,
    Q3_REPORT_CODE,
)

SHARE_COUNT_URL = "https://opendart.fss.or.kr/api/stockTotqySttus.json"
SHARE_COUNT_FILE = "fundamental_dart_share_counts.parquet"
SHARE_COUNT_STATUS_FILE = "fundamental_dart_share_counts_status.parquet"
# data.go.kr GetStkIssuInfoService columns the cache builder reads, plus where the row came from.
ROW_COLUMNS = [
    "corpSeNo", "bizYear", "rcptNo", "dataSno", "stckIssuTcntClsfNm", "stckItmsCd", "stacDt",
    "maxIssuStckTcnt", "trsstcCnt", "otsstcCnt", "reprt_code", "source",
]
STATUS_COLUMNS = ["corp_code", "bsns_year", "reprt_code", "status", "rcept_no", "latest_rcept_no", "fetched_at"]
TARGET_COLUMNS = ["corp_code", "stock_code", "bsns_year", "reprt_code", "latest_rcept_no"]
# data.go.kr marks the total and remark rows with these serial numbers; the builder drops them.
TOTAL_ROW_SNO = {"합계": "101", "비고": "102"}
# December fiscal years only for 2015, where fnlttMultiAcnt (the report-code source) has no data.
DECEMBER_REPORT_CODES = {"03": Q1_REPORT_CODE, "06": HALF_REPORT_CODE, "09": Q3_REPORT_CODE, "12": ANNUAL_REPORT_CODE}


def _count(value: object) -> str:
    text = str(value if value is not None else "").replace(",", "").strip()
    return "" if text in {"", "-"} else text


def normalize_share_rows(items: list[dict], *, stock_code: str, bsns_year: str, reprt_code: str) -> pd.DataFrame:
    """DART stockTotqySttus items -> rows in the data.go.kr format.

    istc_totqy (발행주식의 총수) is the issued count the builder compares with listed shares,
    tesstk_co the treasury shares and distb_stock_co the outstanding shares. The company's common
    code goes in stckItmsCd, as data.go.kr does for every class row.
    """
    rows = []
    for number, item in enumerate(items, start=1):
        label = str(item.get("se", "")).strip()
        rows.append({
            "corpSeNo": str(item.get("corp_code", "")).strip(),
            "bizYear": str(bsns_year),
            "rcptNo": str(item.get("rcept_no", "")).strip(),
            "dataSno": TOTAL_ROW_SNO.get(label, str(number)),
            "stckIssuTcntClsfNm": label,
            "stckItmsCd": stock_code,
            "stacDt": str(item.get("stlm_dt", "")).replace("-", "").strip(),
            "maxIssuStckTcnt": _count(item.get("istc_totqy")),
            "trsstcCnt": _count(item.get("tesstk_co")),
            "otsstcCnt": _count(item.get("distb_stock_co")),
            "reprt_code": reprt_code,
            "source": "dart",
        })
    return pd.DataFrame(rows, columns=ROW_COLUMNS)


def share_count_targets(quarterly_values: pd.DataFrame, disclosures: pd.DataFrame) -> pd.DataFrame:
    """(corp_code, business year, report code) of every periodic report, with its latest receipt.

    Companies whose annual reports all end in December: the report names (period month gives the
    report code), for every year. Others, 2016 on: the report keys of fnlttMultiAcnt (quarterly
    values), which settle which quarter a 분기보고서 covers for any fiscal year end; their 2015
    reports are left out. Report names are needed because quarterly values miss whole years of
    some companies (banks and insurers, e.g. 005830 2016-2022), whose share tables DART still has.
    """
    keys = quarterly_values[["corp_code", "stock_code", "bsns_year", "reprt_code", "rcept_no"]].astype(str)
    keys = keys.groupby(["corp_code", "stock_code", "bsns_year", "reprt_code"], as_index=False)["rcept_no"].max()
    periodic = disclosures[disclosures["report_nm"].str.contains("사업보고서|반기보고서|분기보고서", na=False)].copy()
    periodic["period"] = periodic["report_nm"].str.extract(r"\((\d{4}\.\d{2})\)")[0].fillna("")
    annual_months = periodic.loc[periodic["report_nm"].str.contains("사업보고서"), ["corp_code", "period"]]
    december = annual_months.groupby("corp_code")["period"].agg(lambda p: bool(p.str.endswith(".12").all()))
    named = periodic[periodic["period"].str.match(r"20\d\d\.") & periodic["corp_code"].map(december).eq(True)].copy()
    named["bsns_year"] = named["period"].str[:4]
    named["reprt_code"] = named["period"].str[5:].map(DECEMBER_REPORT_CODES)
    named = named.dropna(subset=["reprt_code"]).astype({"stock_code": str, "corp_code": str, "rcept_no": str})
    named = named[named["bsns_year"].ge("2015")]
    targets = pd.concat([named[keys.columns], keys], ignore_index=True)
    targets = targets.groupby(["corp_code", "stock_code", "bsns_year", "reprt_code"], as_index=False)["rcept_no"].max()
    targets = targets.rename(columns={"rcept_no": "latest_rcept_no"})
    targets = targets[targets["stock_code"].str.len().eq(6)]
    return targets.drop_duplicates(["corp_code", "bsns_year", "reprt_code"], keep="last")[TARGET_COLUMNS].reset_index(
        drop=True)


def requests_to_make(targets: pd.DataFrame, status: pd.DataFrame, priority_codes: set[str] | None = None) -> pd.DataFrame:
    """Targets never requested, or whose latest receipt is newer than the one last requested for.

    A newer receipt is a correction: the refetch returns it, and the earlier rows stay stored.
    Priority stock codes go first; otherwise newest business year first.
    """
    keys = ["corp_code", "bsns_year", "reprt_code"]
    merged = targets.merge(status[[*keys, "latest_rcept_no"]].rename(columns={"latest_rcept_no": "_seen"}), on=keys,
                           how="left")
    todo = merged[merged["_seen"].isna() | merged["latest_rcept_no"].gt(merged["_seen"].fillna(""))].drop(
        columns="_seen")
    order = todo.assign(_first=todo["stock_code"].isin(priority_codes or set()))
    order = order.sort_values(["_first", "bsns_year", "corp_code", "reprt_code"], ascending=[False, False, True, True])
    return order.drop(columns="_first").reset_index(drop=True)


# Report bodies (document.xml): the "주식의 총수" table of the original filing, for reports whose
# structured table is empty (Samsung 2015-2016) or was replaced by a later correction.
DOCUMENT_URL = "https://opendart.fss.or.kr/api/document.xml"
_ROW_KEYS = {
    "issued": ("발행주식의총수", "발행주식총수"),
    "treasury": ("자기주식수", "자기주식"),
    "outstanding": ("유통주식수", "유통주식"),
}
_CELL = re.compile(r"<(T[DHE])\b([^>]*)>(.*?)</\1>", re.S | re.I)
_ROW = re.compile(r"<TR\b[^>]*>(.*?)</TR>", re.S | re.I)


def _cell_text(html: str) -> str:
    text = re.sub(r"<[^>]+>", "", html).replace("&cr;", " ").replace("&nbsp;", " ")
    return re.sub(r"\s+", " ", text).strip()


def _table_rows(table: str) -> list[list[str]]:
    return [[_cell_text(cell[2]) for cell in _CELL.findall(row)] for row in _ROW.findall(table)]


def _number(text: str) -> str | None:
    """'145,069,337' -> '145069337', '-' -> '', anything else -> None (not a count cell)."""
    compact = text.replace(",", "").replace(" ", "")
    if compact in {"-", ""}:
        return ""
    return compact if compact.isdigit() else None


def _tables_after_headings(document: str, per_heading: int = 3):
    """Start offsets of the first few tables after each "주식의 총수" heading (the first is often
    the 기준일/단위 caption)."""
    seen = set()
    for heading in re.finditer(r"주식의\s*총수", document):
        start = heading.end()
        for _ in range(per_heading):
            start = document.find("<TABLE", start)
            if start < 0:
                return
            if start not in seen:
                seen.add(start)
                yield start
            start += 6


def parse_share_table(document: str) -> list[dict[str, str]]:
    """Share classes of the "주식의 총수" table: label, issued, treasury, outstanding (digits or "").

    The table is the first one near a "주식의 총수" heading that has issued, treasury and
    outstanding rows. Class labels come from the header row that ends with 합계; each count row
    gives its first numeric cells in that order. Returns [] when no such table is found; callers
    validate the counts (issued equal to listed shares, issued - treasury = outstanding).
    """
    for start in _tables_after_headings(document):
        end = document.find("</TABLE>", start)
        rows = _table_rows(document[start:end])
        keyed: dict[str, list[str]] = {}
        classes: list[str] = []
        for cells in rows:
            compact = [re.sub(r"\s", "", c) for c in cells]  # '합 계' (JB금융 2016)
            if not classes and "합계" in compact and not any(_number(c) not in (None, "") for c in cells):
                # A one-row header starts with the row-label column ('구 분'); count rows put their
                # label in a non-number cell, so only class columns line up with the numbers.
                classes = [c for c in compact[: compact.index("합계") + 1] if c and "구분" not in c
                           and c != "주식의종류"]
                continue
            label = re.sub(r"[\sⅠ-Ⅻ\.()\-]", "", next((c for c in cells if _number(c) is None), ""))
            for key, words in _ROW_KEYS.items():
                if key not in keyed and any(word in label for word in words) and "발행할" not in label \
                        and not label.startswith("현재까지"):
                    keyed[key] = [n for n in (_number(c) for c in cells) if n is not None]
        if classes and len(keyed) == 3:
            return [
                {"label": label, **{key: values[i] if i < len(values) else "" for key, values in keyed.items()}}
                for i, label in enumerate(classes)
            ]
    return []


def document_share_rows(document: str, *, rcept_no: str, corp_code: str, stock_code: str, bsns_year: str,
                        reprt_code: str, statement_date: str) -> pd.DataFrame:
    """parse_share_table rows in the data.go.kr format (source "document")."""
    items = [{"rcept_no": rcept_no, "corp_code": corp_code, "se": row["label"], "istc_totqy": row["issued"],
              "tesstk_co": row["treasury"], "distb_stock_co": row["outstanding"], "stlm_dt": statement_date}
             for row in parse_share_table(document)]
    rows = normalize_share_rows(items, stock_code=stock_code, bsns_year=bsns_year, reprt_code=reprt_code)
    rows["source"] = "document"
    return rows


DOCUMENT_STATUS_FILE = "fundamental_dart_share_count_documents_status.parquet"
DOCUMENT_STATUS_COLUMNS = ["rcept_no", "status", "classes", "fetched_at"]
DOCUMENT_TARGET_COLUMNS = ["corp_code", "stock_code", "period_ym", "rcept_no", "bsns_year", "reprt_code",
                           "statement_date"]


def _has_counts(rows: pd.DataFrame) -> pd.Series:
    """Per receipt: whether any class row (not total or remark) has an issued count."""
    classes = rows[~rows["dataSno"].isin(set(TOTAL_ROW_SNO.values()))]
    return classes.groupby("rcptNo")["maxIssuStckTcnt"].agg(lambda v: bool(v.astype(str).str.len().gt(0).any()))


def document_targets(versions: pd.DataFrame, share_rows: pd.DataFrame, share_status: pd.DataFrame,
                     corp_stock: dict[str, str]) -> pd.DataFrame:
    """Filings whose share counts only the report body has.

    versions: every filing of the periodic reports (dart_xbrl annual_/quarter_filing_versions).
    A filing needs its body when the structured table of its report came from a later correction
    (every earlier filing; DART serves the latest one only), when that table has no counts (the
    filing itself and earlier ones), or when DART had no table for the report at all.
    """
    versions = versions.copy()
    versions["stock_code"] = versions["corp_code"].map(corp_stock)
    versions = versions.dropna(subset=["stock_code"])
    rows = share_rows[share_rows["source"].eq("dart")] if "source" in share_rows else share_rows
    served = rows.assign(period_ym=rows["stacDt"].str[:6]).groupby(["corpSeNo", "period_ym"], as_index=False).agg(
        served=("rcptNo", "max"), reprt_code=("reprt_code", "first"), bsns_year=("bizYear", "first"))
    served["served_has_counts"] = served["served"].map(_has_counts(rows)).astype("boolean").fillna(False).astype(bool)
    served = served.rename(columns={"corpSeNo": "corp_code"})
    no_table = share_status[share_status["status"].eq("no_data")]
    no_table = versions.merge(no_table[["latest_rcept_no"]].rename(columns={"latest_rcept_no": "rcept_no"}),
                              on="rcept_no")[["corp_code", "period_ym"]].drop_duplicates().assign(no_table=True)
    merged = versions.merge(served, on=["corp_code", "period_ym"], how="left").merge(
        no_table, on=["corp_code", "period_ym"], how="left")
    earlier = merged["served"].notna() & merged["rcept_no"].lt(merged["served"].fillna(""))
    blank = merged["served"].notna() & merged["rcept_no"].le(merged["served"].fillna("")) & ~merged[
        "served_has_counts"].astype(bool)
    need = merged[earlier | blank | merged["no_table"].eq(True)].copy()
    need["bsns_year"] = need["bsns_year"].fillna(need["period_ym"].str[:4])
    need["reprt_code"] = need["reprt_code"].fillna("")
    need["statement_date"] = (pd.to_datetime(need["period_ym"], format="%Y%m") + pd.offsets.MonthEnd(0)).dt.strftime(
        "%Y%m%d")
    return need[DOCUMENT_TARGET_COLUMNS].drop_duplicates("rcept_no").reset_index(drop=True)


def merge_dart_sources(rows: pd.DataFrame) -> pd.DataFrame:
    """One row set per receipt in the DART file: structured rows, or body rows where the structured
    rows of that receipt have no counts (or there are none)."""
    if "source" not in rows or not rows["source"].eq("document").any():
        return rows
    structured = rows[rows["source"].ne("document")]
    usable = _has_counts(structured)
    usable = set(usable[usable].index)
    documents = rows[rows["source"].eq("document") & ~rows["rcptNo"].isin(usable)]
    return pd.concat([structured[~structured["rcptNo"].isin(set(documents["rcptNo"]))], documents],
                     ignore_index=True)
