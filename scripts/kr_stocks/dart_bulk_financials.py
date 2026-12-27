"""Point-in-time table of every financial-statement item (KR listed companies).

Two sources, one long table (one row per company, period, report, statement and item):

- source "bulk": OpenDART 재무정보 일괄다운로드 zips (data/kr_stocks/raw/dart_bulk). They hold
  the latest version of every filing as of the zip's file date; balance sheet (BS), income
  statements (PL: 손익계산서 and 포괄손익계산서) and cash flows (CF). The statement of
  changes in equity (CE) is a matrix by equity component and is not read.
- source "xbrl": the stored XBRL instances (data/kr_stocks/raw/fundamental_xbrl_instances),
  which include every earlier version (original and corrections) of annual and quarterly
  reports, read with dart_xbrl.parse_instance_facts. Labels and sheets come from the filing's
  stored linkbases (data/kr_stocks/raw/fundamental_xbrl_linkbases) when they exist.

Each row carries the filing it belongs to (rcept_no, rcept_dt, version, n_versions) from the
DART disclosure list. A bulk row belongs to the final filing of its period; bulk_stale marks
rows whose final filing is dated after the zip's file date (the zip may hold an older
version). Columns:

    source, stock_code, corp_code, market, report (Q1|H1|Q3|FY), period_end (YYYYMMDD),
    statement ("110" consolidated | "120" separate), sheet (BS|IS|CIS|CF|CE), tag, label,
    currency, value, value_3m, rcept_no, rcept_dt, version, n_versions, file_date,
    bulk_stale

value is the instant value (BS), the fiscal-year-to-date value (IS, CIS, CF; the whole
fiscal year for FY, also when it is not 12 months) and value_3m the quarter alone. Bulk
rows give value_3m for IS and CIS of quarterly reports only (NaN in financial-sector
quarterly files, which give the cumulative value only); XBRL rows give it for every
80-100 day value of a quarterly report, cash flows included. In a first quarter a blank
column is filled from the other (bulk files where the two differ keep both as filed). Item codes of
the 2010 IFRS taxonomy ("ifrs_") are written as "ifrs-full_". XBRL rows have no market;
their label is the Korean standard label of the filing's label linkbase and their sheet the
first statement (BS, IS, CIS, CF, CE) the presentation linkbase shows the item in, both ""
without stored linkbases or for items not there; their currency comes from the value's
unit. XBRL rows also include notes
and equity-statement totals tagged with only the consolidated/separate member, so the two
sources do not hold exactly the same items. n_versions and the final flag use today's
disclosure list: point-in-time use must select versions by rcept_dt, not by them.

Output: <out-dir>/facts_<source>_<year>.parquet by period_end year, calc_xbrl_<year>.parquet
(the calculation arcs of the XBRL filings: stock_code, corp_code, report, period_end, rcept_no,
rcept_dt, role, parent, child, weight) and facts_report.json.

Usage:
    py scripts/kr_stocks/dart_bulk_financials.py
    py scripts/kr_stocks/dart_bulk_financials.py --years 2023,2024 --sources bulk
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import datetime
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.kr_stocks.dart_xbrl import (
    annual_filing_versions,
    parse_instance_facts,
    parse_linkbase_calculations,
    parse_linkbase_labels,
    parse_linkbase_sheets,
    quarter_filing_versions,
    unit_scale_factors,
)

RAW_DIR = ROOT / "data" / "kr_stocks" / "raw"
DEFAULT_BULK_DIR = RAW_DIR / "dart_bulk"
DEFAULT_XBRL_DIR = RAW_DIR / "fundamental_xbrl_instances"
DEFAULT_LINKBASE_DIR = RAW_DIR / "fundamental_xbrl_linkbases"
DEFAULT_OUT_DIR = RAW_DIR / "fundamental_facts"
DISCLOSURES_FILE = RAW_DIR / "fundamental_disclosures.parquet"
CORP_MAP_FILE = RAW_DIR / "fundamental_corp_map.parquet"

ZIP_NAME = re.compile(r"^(\d{4})_([1-4])Q_(BS|PL|CF|CE)_(\d{8})\d*\.zip$")
REPORT_BY_QUARTER = {"1": "Q1", "2": "H1", "3": "Q3", "4": "FY"}
MEMBER_SHEET = {"01": "BS", "02": "IS", "03": "CIS", "04": "CF"}
SHEET_ORDER = {"BS": 0, "IS": 1, "CIS": 2, "CF": 3}
META_COLUMNS = (
    "재무제표종류", "종목코드", "회사명", "시장구분", "업종", "업종명",
    "결산월", "결산기준일", "보고서종류", "통화", "항목코드", "항목명",
)
FACT_COLUMNS = [
    "source", "stock_code", "corp_code", "market", "report", "period_end", "statement",
    "sheet", "tag", "label", "currency", "value", "value_3m", "value_prior", "value_prior_3m",
    "rcept_no", "rcept_dt", "version", "n_versions", "file_date", "bulk_stale",
]
VALUE_COLUMNS = ("value", "value_3m", "value_prior", "value_prior_3m")
# Period word of a quarterly report in the bulk headers (전기 1분기 누적, 전기3분기, ...).
REPORT_PERIOD_WORD = {"Q1": "1분기", "H1": "반기", "Q3": "3분기"}
KEY_COLUMNS = ["source", "stock_code", "report", "period_end", "statement", "tag"]
CALC_COLUMNS = ["stock_code", "corp_code", "report", "period_end", "rcept_no", "rcept_dt",
                "role", "parent", "child", "weight"]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--bulk-dir", default=str(DEFAULT_BULK_DIR))
    parser.add_argument("--xbrl-dir", default=str(DEFAULT_XBRL_DIR))
    parser.add_argument("--linkbase-dir", default=str(DEFAULT_LINKBASE_DIR))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--sources", default="bulk,xbrl", help="Comma list of bulk, xbrl.")
    parser.add_argument("--years", default="", help="Comma list of period_end years; default all.")
    return parser.parse_args()


# ---------------------------------------------------------------- bulk files


def bulk_zip_files(bulk_dir: Path) -> pd.DataFrame:
    """One row per bulk zip: path, year, report, kind (BS|PL|CF|CE), file_date.

    When the folder holds several zips of the same year, report and kind (an older and a
    re-generated one), only the latest file date is kept.
    """
    rows = []
    for path in sorted(bulk_dir.glob("*.zip")):
        match = ZIP_NAME.match(path.name)
        if match is None:
            continue
        year, quarter, kind, file_date = match.groups()
        rows.append(
            {"path": path, "year": int(year), "report": REPORT_BY_QUARTER[quarter],
             "kind": kind, "file_date": file_date}
        )
    files = pd.DataFrame(rows, columns=["path", "year", "report", "kind", "file_date"])
    if files.empty:
        return files
    files = files.sort_values(["year", "report", "kind", "file_date"])
    return files.drop_duplicates(["year", "report", "kind"], keep="last").reset_index(drop=True)


def _member_sheet(name: str) -> str:
    match = re.search(r"_(0\d)_", name)
    return MEMBER_SHEET.get(match.group(1), "") if match else ""


def _amount(series: pd.Series) -> pd.Series:
    text = series.fillna("").astype(str).str.strip().str.replace(",", "", regex=False)
    return pd.to_numeric(text.where(text.ne("")), errors="coerce").astype("float64")


def _value_columns(columns: list[str]) -> tuple[str | None, str | None]:
    """(value column, 3-month column) of a bulk member file header.

    value: the first current-period column (당기...) that is not a 3-month column.
    3-month: the current-period column with 3개월. Headers differ by year and sheet
    (당기, 당기 1분기말, 당기 반기 누적, 당기3분기, ...).
    """
    current = [column for column in columns if column.replace(" ", "").startswith("당기")]
    three = [column for column in current if "3개월" in column]
    value = [column for column in current if "3개월" not in column]
    return (value[0] if value else None), (three[0] if three else None)


def _prior_columns(columns: list[str], sheet: str, report: str) -> tuple[str | None, str | None]:
    """(value_prior column, value_prior_3m column) of a bulk member file header: the previous
    year's same period (전기 1분기 누적, 전기 1분기 3개월, 전기3분기; 전기 in an annual file) for
    flows, the previous fiscal year end (전기말, 전기) for the balance sheet. A quarterly flow file
    without a same-period column has none (its 전기 is the whole previous year)."""
    prior = [column for column in columns if column.replace(" ", "").startswith("전기")]
    three = [column for column in prior if "3개월" in column]
    value = [column for column in prior if "3개월" not in column]
    if report != "FY" and sheet != "BS":
        word = REPORT_PERIOD_WORD.get(report, "")
        value = [column for column in value if word and word in column.replace(" ", "")]
    return (value[0] if value else None), (three[0] if three else None)


def read_bulk_member(raw: bytes, sheet: str, report: str) -> pd.DataFrame:
    """Rows of one bulk member text file (cp949, tab separated) in FACT_COLUMNS form,
    without the filing columns."""
    frame = pd.read_csv(
        BytesIO(raw), sep="\t", encoding="cp949", dtype=str, index_col=False,
        keep_default_na=False, na_values=[], quoting=3,
    )
    frame.columns = [str(column).strip() for column in frame.columns]
    missing = [column for column in META_COLUMNS if column not in frame.columns]
    if missing:
        raise ValueError(f"bulk file is missing columns {missing}")
    value_column, three_column = _value_columns(list(frame.columns))
    if value_column is None:
        raise ValueError(f"bulk file has no current-period column: {list(frame.columns)}")
    prior_column, prior_three_column = _prior_columns(list(frame.columns), sheet, report)
    kind = frame["재무제표종류"].str.strip()
    tag = frame["항목코드"].str.strip().str.replace(r"^ifrs_", "ifrs-full_", regex=True)
    out = pd.DataFrame(
        {
            "stock_code": frame["종목코드"].str.strip().str.strip("[]").str.strip(),
            "market": frame["시장구분"].str.strip(),
            "report": report,
            "period_end": frame["결산기준일"].str.strip().str.replace("-", "", regex=False),
            "statement": np.where(kind.str.contains("연결"), "110", "120"),
            "sheet": sheet,
            "tag": tag,
            "label": frame["항목명"].str.strip(),
            "currency": frame["통화"].str.strip(),
            "value": _amount(frame[value_column]),
            "value_3m": _amount(frame[three_column]) if three_column else np.nan,
            "value_prior": _amount(frame[prior_column]) if prior_column else np.nan,
            "value_prior_3m": _amount(frame[prior_three_column]) if prior_three_column else np.nan,
        }
    )
    q1_disagree = 0
    if report == "Q1" and sheet in ("IS", "CIS"):
        # The first quarter's cumulative and 3-month columns are the same period; a blank
        # one is filled from the other. When both are filled and differ, neither column was
        # consistently right (OpenDART fnlttMultiAcnt mostly agreed with the cumulative
        # one), so both stay as filed and are only counted.
        both = out["value"].notna() & out["value_3m"].notna()
        q1_disagree = int((both & (out["value"] - out["value_3m"]).abs().gt(0.5)).sum())
        cumulative = out["value"].copy()
        out["value"] = out["value"].fillna(out["value_3m"])
        out["value_3m"] = out["value_3m"].fillna(cumulative)
        prior_cumulative = out["value_prior"].copy()
        out["value_prior"] = out["value_prior"].fillna(out["value_prior_3m"])
        out["value_prior_3m"] = out["value_prior_3m"].fillna(prior_cumulative)
    valid = (
        out["stock_code"].str.fullmatch(r"[0-9A-Z]{6}")
        & out["tag"].ne("")
        & out["period_end"].str.fullmatch(r"\d{8}")
        & (out["value"].notna() | out["value_3m"].notna())
    )
    out = out[valid.fillna(False)].copy()
    out.attrs["q1_disagree"] = q1_disagree
    return out


def read_bulk_zip(path: Path, report: str) -> tuple[pd.DataFrame, dict[str, int]]:
    parts, stats = [], {"members": 0, "members_skipped": 0, "q1_disagree": 0}
    with ZipFile(path) as archive:
        for info in archive.infolist():
            name = info.filename.encode("cp437").decode("cp949", errors="replace")
            sheet = _member_sheet(name)
            if not sheet:
                stats["members_skipped"] += 1
                continue
            stats["members"] += 1
            part = read_bulk_member(archive.read(info), sheet, report)
            stats["q1_disagree"] += part.attrs.get("q1_disagree", 0)
            parts.append(part)
    frame = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    return frame, stats


def dedupe_facts(frame: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """One row per KEY_COLUMNS, keeping the latest file date, then the first sheet in
    BS, IS, CIS, CF order.

    Returns the rows and the number of dropped duplicates whose value differs from the
    kept one (by more than 0.5 won).
    """
    if frame.empty:
        return frame, 0
    order = frame["sheet"].map(SHEET_ORDER).fillna(9) if "sheet" in frame else 0
    newest = frame["file_date"].astype(str).map(lambda text: -int(text) if text.isdigit() else 0)
    frame = frame.assign(_order=order, _newest=newest).sort_values(
        [*KEY_COLUMNS, "_newest", "_order"], kind="mergesort"
    )
    duplicated = frame.duplicated(KEY_COLUMNS, keep="first")
    group = frame.groupby(KEY_COLUMNS, sort=False, observed=True).ngroup().to_numpy()
    kept = pd.Series(frame.loc[~duplicated, "value"].to_numpy()[group], index=frame.index)
    differs = (frame["value"] - kept).abs().gt(0.5) | (frame["value"].isna() != kept.isna())
    conflicts = int((duplicated & differs).sum())
    return frame[~duplicated].drop(columns=["_order", "_newest"]).reset_index(drop=True), conflicts


# ---------------------------------------------------------------- filings


def filing_versions(disclosures: pd.DataFrame) -> pd.DataFrame:
    """Annual and quarterly filing versions with annual (bool) and n_versions."""
    annual = annual_filing_versions(disclosures).assign(annual=True)
    quarter = quarter_filing_versions(disclosures).assign(annual=False)
    versions = pd.concat([annual, quarter], ignore_index=True)
    versions["n_versions"] = versions.groupby(["corp_code", "period_ym", "annual"])[
        "rcept_no"
    ].transform("size")
    return versions


def attach_final_filing(
    facts: pd.DataFrame, versions: pd.DataFrame, corp_map: pd.DataFrame
) -> pd.DataFrame:
    """Bulk rows with corp_code and the final filing of their period."""
    mapping = corp_map[["stock_code", "corp_code"]].astype(str).drop_duplicates("stock_code")
    out = facts.merge(mapping, on="stock_code", how="left")
    out["corp_code"] = out["corp_code"].fillna("")
    final = versions[versions["is_final"]][
        ["corp_code", "period_ym", "annual", "rcept_no", "rcept_dt", "version", "n_versions"]
    ]
    out["period_ym"] = out["period_end"].str.slice(0, 6)
    out["annual"] = out["report"].eq("FY")
    out = out.merge(final, on=["corp_code", "period_ym", "annual"], how="left", validate="many_to_one")
    out = out.drop(columns=["period_ym", "annual"])
    out["rcept_no"] = out["rcept_no"].fillna("")
    out["rcept_dt"] = out["rcept_dt"].fillna("")
    out["bulk_stale"] = out["rcept_dt"].ne("") & (out["rcept_dt"] > out["file_date"])
    return out


# ---------------------------------------------------------------- xbrl


def _report_kind(filing: pd.Series) -> str:
    if bool(filing["annual"]):
        return "FY"
    return "H1" if "반기보고서" in str(filing["report_nm"]) else "Q"


def read_xbrl_facts(
    instances: list[tuple[str, Path]], by_rcept: pd.DataFrame, corp_map: pd.DataFrame,
    linkbase_dir: Path | None = None,
) -> tuple[pd.DataFrame, dict[str, int], pd.DataFrame]:
    """Facts of the given (rcept_no, path) instances, and their calculation arcs; by_rcept is
    filing_versions indexed by rcept_no. Labels, sheets and arcs come from
    <linkbase_dir>/<rcept_no>.zip when it exists."""
    stock_by_corp = (
        corp_map[["corp_code", "stock_code"]].astype(str).drop_duplicates("corp_code")
        .set_index("corp_code")["stock_code"]
    )
    stats = {"parse_error": 0, "no_period": 0, "ok": 0, "with_linkbases": 0, "linkbase_error": 0}
    parts = []
    calc_parts = []
    for rcept_no, path in instances:
        filing = by_rcept.loc[rcept_no]
        try:
            report, period_end, rows = parse_instance_facts(
                gzip.decompress(path.read_bytes()), str(filing["period_ym"]), _report_kind(filing)
            )
        except (ET.ParseError, ValueError, OSError, EOFError):
            stats["parse_error"] += 1
            continue
        if not rows:
            stats["no_period"] += 1
            continue
        stats["ok"] += 1
        part = pd.DataFrame(
            rows, columns=["statement", "tag", "value", "value_3m", "currency", "value_prior", "value_prior_3m"]
        )
        part["label"] = ""
        part["sheet"] = ""
        linkbase_path = linkbase_dir / f"{rcept_no}.zip" if linkbase_dir is not None else None
        if linkbase_path is not None and linkbase_path.exists():
            try:
                stored = linkbase_path.read_bytes()
                labels, sheets = parse_linkbase_labels(stored), parse_linkbase_sheets(stored)
                arcs = parse_linkbase_calculations(stored)
            except (ET.ParseError, ValueError, OSError, BadZipFile):
                stats["linkbase_error"] += 1
            else:
                stats["with_linkbases"] += 1
                part["label"] = part["tag"].map(labels).fillna("")
                part["sheet"] = part["tag"].map(sheets).fillna("")
                if arcs:
                    calc = pd.DataFrame(arcs, columns=["role", "parent", "child", "weight"])
                    calc["report"] = report
                    calc["period_end"] = period_end
                    calc["rcept_no"] = rcept_no
                    calc_parts.append(calc)
        part["report"] = report
        part["period_end"] = period_end
        part["corp_code"] = str(filing["corp_code"])
        part["stock_code"] = stock_by_corp.get(str(filing["corp_code"]), "")
        part["rcept_no"] = rcept_no
        part["rcept_dt"] = str(filing["rcept_dt"])
        part["version"] = int(filing["version"])
        part["n_versions"] = int(filing["n_versions"])
        parts.append(part)
    frame = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    if not frame.empty:
        frame["source"] = "xbrl"
        frame["market"] = ""
        frame["file_date"] = ""
        frame["bulk_stale"] = False
    calc = pd.concat(calc_parts, ignore_index=True) if calc_parts else pd.DataFrame(columns=CALC_COLUMNS)
    if not calc.empty:
        filings = by_rcept.loc[calc["rcept_no"]]
        calc["corp_code"] = filings["corp_code"].astype(str).to_numpy()
        calc["stock_code"] = calc["corp_code"].map(stock_by_corp).fillna("")
        calc["rcept_dt"] = filings["rcept_dt"].astype(str).to_numpy()
    return frame, stats, calc.reindex(columns=CALC_COLUMNS)


# ---------------------------------------------------------------- output


def normalize_facts(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.reindex(columns=FACT_COLUMNS).copy()
    for column in VALUE_COLUMNS:
        out[column] = pd.to_numeric(out[column], errors="coerce").astype("float64")
    out["version"] = pd.to_numeric(out["version"], errors="coerce").astype("Int16")
    out["n_versions"] = pd.to_numeric(out["n_versions"], errors="coerce").astype("Int16")
    out["bulk_stale"] = out["bulk_stale"].fillna(False).astype(bool)
    for column in FACT_COLUMNS:
        if column not in (*VALUE_COLUMNS, "version", "n_versions", "bulk_stale"):
            out[column] = out[column].fillna("").astype(str)
    out = out.sort_values(
        ["stock_code", "period_end", "report", "rcept_no", "statement", "tag"], kind="mergesort"
    ).reset_index(drop=True)
    for column in ("source", "stock_code", "corp_code", "market", "report", "period_end",
                   "statement", "sheet", "tag", "label", "currency", "rcept_no", "rcept_dt",
                   "file_date"):
        out[column] = out[column].astype("category")
    return out


def _normalize_calc(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.reindex(columns=CALC_COLUMNS).copy()
    out["weight"] = pd.to_numeric(out["weight"], errors="coerce").astype("float64")
    for column in CALC_COLUMNS:
        if column != "weight":
            out[column] = out[column].fillna("").astype(str).astype("category")
    return out.sort_values(["stock_code", "period_end", "rcept_no", "role", "parent", "child"],
                           kind="mergesort").reset_index(drop=True)


def _write_parquet(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".parquet.tmp")
    frame.to_parquet(temporary, index=False)
    temporary.replace(path)


def build_bulk(
    bulk_dir: Path, out_dir: Path, versions: pd.DataFrame, corp_map: pd.DataFrame,
    years: set[int] | None,
) -> dict[str, object]:
    """Read the bulk zips by file year and write facts_bulk_<period year>.parquet.

    A file year can hold periods ending in the year before or after (non-December fiscal
    years), so a period year is written only after the next file year has been read.
    """
    files = bulk_zip_files(bulk_dir)
    files = files[files["kind"].ne("CE")]
    if years:
        files = files[files["year"].map(lambda year: any(abs(year - want) <= 1 for want in years))]
    totals: dict[str, object] = {
        "zips": len(files), "members": 0, "members_skipped": 0, "q1_disagree": 0, "duplicate_conflicts": 0,
        "no_corp_rows": 0, "no_filing_rows": 0, "stale_rows": 0, "written": {},
    }
    pending: dict[int, list[pd.DataFrame]] = {}
    flushed: set[int] = set()

    def flush(up_to: int | None) -> None:
        for period_year in sorted(pending):
            if up_to is not None and period_year > up_to:
                continue
            parts = pending.pop(period_year)
            if period_year in flushed:
                raise RuntimeError(
                    f"bulk rows for period year {period_year} came after that year was written; "
                    "a zip year holds periods more than one year away"
                )
            flushed.add(period_year)
            if years and period_year not in years:
                continue
            facts, conflicts = dedupe_facts(pd.concat(parts, ignore_index=True))
            totals["duplicate_conflicts"] += conflicts
            totals["no_corp_rows"] += int(facts["corp_code"].eq("").sum())
            totals["no_filing_rows"] += int(facts["rcept_no"].eq("").sum())
            totals["stale_rows"] += int(facts["bulk_stale"].sum())
            part = normalize_facts(facts)
            _write_parquet(part, out_dir / f"facts_bulk_{period_year}.parquet")
            totals["written"][str(period_year)] = len(part)
            print(f"bulk {period_year}: {len(part):,} rows", flush=True)

    for year, group in files.groupby("year", sort=True):
        for row in group.itertuples(index=False):
            frame, member_stats = read_bulk_zip(row.path, row.report)
            totals["members"] += member_stats["members"]
            totals["members_skipped"] += member_stats["members_skipped"]
            totals["q1_disagree"] += member_stats["q1_disagree"]
            if frame.empty:
                continue
            frame = attach_final_filing(frame.assign(file_date=row.file_date, source="bulk"), versions, corp_map)
            period_year = frame["period_end"].str.slice(0, 4).astype(int)
            for value in period_year.unique():
                pending.setdefault(int(value), []).append(frame[period_year.eq(value)])
        flush(int(year) - 1)
    flush(None)
    return totals


def build_xbrl(
    xbrl_dir: Path, out_dir: Path, versions: pd.DataFrame, corp_map: pd.DataFrame,
    years: set[int] | None, linkbase_dir: Path | None = None,
) -> dict[str, object]:
    """Parse the stored instances period year by period year (the year comes from the
    filing's report name) and write facts_xbrl_<period year>.parquet and
    calc_xbrl_<period year>.parquet."""
    by_rcept = versions.drop_duplicates("rcept_no").set_index("rcept_no")
    paths = pd.Series({path.name.split(".", 1)[0]: path for path in xbrl_dir.glob("*.xbrl.gz")})
    known = paths[paths.index.isin(by_rcept.index)]
    totals: dict[str, object] = {"instances": len(paths), "unknown_filing": int(len(paths) - len(known)),
                                 "parse_error": 0, "no_period": 0, "ok": 0, "with_linkbases": 0,
                                 "linkbase_error": 0, "written": {}, "calc_written": {}}
    period_year = by_rcept.loc[known.index, "period_ym"].str.slice(0, 4).astype(int)
    for value in sorted(period_year.unique()):
        if years and value not in years:
            continue
        subset = known[period_year.eq(value).to_numpy()]
        frame, stats, calc = read_xbrl_facts(list(subset.items()), by_rcept, corp_map, linkbase_dir)
        for key in ("parse_error", "no_period", "ok", "with_linkbases", "linkbase_error"):
            totals[key] += stats[key]
        if frame.empty:
            continue
        calc = calc[calc["period_end"].str.slice(0, 4).eq(str(value))]
        _write_parquet(_normalize_calc(calc), out_dir / f"calc_xbrl_{value}.parquet")
        totals["calc_written"][str(value)] = len(calc)
        # A period month can fall in the next year only for odd report names; keep by
        # the parsed period_end year as for the bulk rows.
        for written_year, part in frame.groupby(frame["period_end"].str.slice(0, 4).astype(int)):
            if written_year != value:
                totals.setdefault("other_year_rows", 0)
                totals["other_year_rows"] += len(part)
                continue
            facts = normalize_facts(part)
            _write_parquet(facts, out_dir / f"facts_xbrl_{value}.parquet")
            totals["written"][str(value)] = len(facts)
            print(f"xbrl {value}: {len(facts):,} rows", flush=True)
    return totals


# ---------------------------------------------------------------- cache items

FACT_COLUMN_PREFIX = "fundamental_fact_"
FACT_ITEM_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
# Quarterly fact frames are fundamental_fact_q_<name> and fundamental_fact_ttm_<name>.
QUARTERLY_FACT_PREFIXES = ("q_", "ttm_")
ANNUAL_REPORTS = ("FY",)
NET_INCOME_TAG = "ifrs-full_ProfitLoss"
OWNERS_NET_INCOME_TAG = "ifrs-full_ProfitLossAttributableToOwnersOfParent"
NCI_PROFIT_TAG = "ifrs-full_ProfitLossAttributableToNoncontrollingInterests"
NCI_EQUITY_TAG = "ifrs-full_NoncontrollingInterests"
EQUITY_TAG = "ifrs-full_Equity"
OWNERS_EQUITY_TAG = "ifrs-full_EquityAttributableToOwnersOfParent"
NCI_COMPREHENSIVE_TAG = "ifrs-full_ComprehensiveIncomeAttributableToNoncontrollingInterests"
# Income-statement items read only as evidence that non-controlling interests exist (owners equity rule 2).
EQUITY_NCI_EVIDENCE_TAGS = (NCI_PROFIT_TAG, NCI_COMPREHENSIVE_TAG, OWNERS_NET_INCOME_TAG, NET_INCOME_TAG)
# Same-filing values compared with the annual events (already unit-corrected) to find
# filings whose facts are 1,000x or 1,000,000x too large (DATA-027).
UNIT_CHECK_TAGS = {
    "fundamental_total_assets": "ifrs-full_Assets",
    "fundamental_total_liabilities": "ifrs-full_Liabilities",
    "fundamental_total_equity": EQUITY_TAG,
    "fundamental_revenue": "ifrs-full_Revenue",
    "fundamental_net_income": NET_INCOME_TAG,
}
FLOW_SHEETS = frozenset({"IS", "CIS", "CF"})
# Owners net income written under a company code: a bulk income-statement row labelled as the
# owners' share plus a row labelled non-controlling must add up to net income.
SPLIT_SHEETS = ("IS", "CIS")
# Owners equity: a balance-sheet row labelled as the owners' share plus a row labelled
# non-controlling must add up to total equity.
EQUITY_SPLIT_SHEETS = ("BS",)
SPLIT_TOLERANCE = 1.0  # won
NCI_LABEL = "비지배"
# 소수주주 / 외부주주 are the older names of non-controlling interests (2015-2018 bulk files).
NCI_LABEL_WORDS = f"{NCI_LABEL}|소수주주|외부주주"
# 지배기업 alone names the owners' share in lines such as 지배기업순이익 (넷마블); 공동지배기업 (joint
# ventures, 관계기업및공동지배기업투자손익) is another item.
OWNERS_LABEL_WORDS = "소유주|소유지분|지분|귀속|주주|(?<!공동)지배기업"
# Totals written under a company code, read by their label (whitespace removed) when the standard
# code is missing: net income in the income statements and the cash flow statement (whose first line
# is the consolidated profit), total equity, total assets and total liabilities in the balance sheet
# (assets and liabilities only for the check assets - liabilities = total equity). A leading section
# number is allowed; 부채와자본총계 and subtotals such as 유동자산합계 do not match (fullmatch).
TOTAL_LABEL_SHEETS = {"net_income": ("IS", "CIS", "CF"), "equity": ("BS",), "assets": ("BS",),
                      "liabilities": ("BS",)}
TOTAL_LABELS = {
    "net_income": r"(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫIVX\d]+\.?)?(?:연결)?(?:당기|분기|반기|당분기|당반기)?(?:연결)?"
                  r"순(?:이익|손익|손실)(?:\((?:손실|이익)\))?",
    "equity": r"(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩIVX\d]+\.?)?(?:자본총계|총자본|자본합계)",
    "assets": r"(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩIVX\d]+\.?)?자산(?:총계|합계)",
    "liabilities": r"(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩIVX\d]+\.?)?부채(?:총계|합계)",
}
# One rounding unit of a statement filed in thousands of won: the most a cash flow statement's first
# line may differ from the income statement's net income and still be read as the same number.
TOTAL_ROUNDING_TOLERANCE = 1000.0
# A company code whose name ends like the standard owners code (entity..._ProfitLossAttributableToOwnersOfParent)
# is an owners line whatever its label says (_owners_from_line_sum).
OWNERS_CODE_SUFFIX = "ProfitLossAttributableToOwnersOfParent"
ASSETS_TAG = "ifrs-full_Assets"
LIABILITIES_TAG = "ifrs-full_Liabilities"


def parse_fact_items(text: str) -> dict[str, str]:
    """Parse "name=tag,name=tag" into {name: tag}. Names are lower-case snake case; each becomes
    the cache column fundamental_fact_<name>."""
    items: dict[str, str] = {}
    for part in (piece.strip() for piece in str(text or "").split(",")):
        if not part:
            continue
        name, separator, tag = (piece.strip() for piece in part.partition("="))
        if not separator or not tag:
            raise ValueError(f"fact item must be name=tag: {part!r}")
        if not FACT_ITEM_NAME.fullmatch(name):
            raise ValueError(f"fact item name must be lower-case snake case: {name!r}")
        if name.startswith(QUARTERLY_FACT_PREFIXES):
            raise ValueError(f"fact item name must not start with q_ or ttm_ (quarterly columns): {name!r}")
        if name in items:
            raise ValueError(f"duplicate fact item name: {name!r}")
        items[name] = tag
    return items


def fact_tags_needed(items: dict[str, str]) -> set[str]:
    """Item codes attach_annual_facts reads for these items."""
    tags = {*items.values(), *UNIT_CHECK_TAGS.values()}
    if OWNERS_NET_INCOME_TAG in tags:
        tags |= {NCI_PROFIT_TAG, NCI_EQUITY_TAG}
    if OWNERS_EQUITY_TAG in tags:
        tags |= {NCI_EQUITY_TAG, EQUITY_TAG, *EQUITY_NCI_EVIDENCE_TAGS}
    return tags


def _as_text(part: pd.DataFrame) -> pd.DataFrame:
    """part with its category columns as text, the values of astype(str) (missing: "nan"). Rows share the
    text of their category; astype(str) makes a new text for every row, gigabytes for the facts table."""
    for column in part.select_dtypes("category").columns:
        names = np.array([*part[column].cat.categories.astype(str), "nan"], dtype=object)
        part[column] = names[part[column].cat.codes.to_numpy()]  # Missing has code -1: the last name.
    return part


def _contains(column: pd.Series, text: str) -> np.ndarray:
    """Per row: the column's text contains text; looks at each category once."""
    if not isinstance(column.dtype, pd.CategoricalDtype):
        return column.fillna("").astype(str).str.contains(text, regex=False).to_numpy(dtype=bool)
    found = column.cat.categories.astype(str).str.contains(text, regex=False)
    return np.append(np.asarray(found, dtype=bool), False)[column.cat.codes.to_numpy()]


def load_annual_facts(
    facts_dir: Path, tags: set[str], reports: tuple[str, ...] = ANNUAL_REPORTS
) -> pd.DataFrame:
    """Rows of the given tags and reports (default FY) from every facts_<source>_<year>.parquet."""
    columns = ["source", "stock_code", "report", "period_end", "statement", "sheet", "tag", "label", "value", "value_3m",
               "value_prior", "currency", "rcept_no", "bulk_stale"]
    parts = []
    for path in sorted(facts_dir.glob("facts_*_*.parquet")):
        part = pd.read_parquet(
            path, columns=columns, filters=[("report", "in", list(reports)), ("tag", "in", sorted(tags))]
        )
        parts.append(_as_text(part))
    if not parts:
        raise FileNotFoundError(f"no facts_*_*.parquet in {facts_dir}")
    return pd.concat(parts, ignore_index=True)


def load_annual_split_rows(
    facts_dir: Path,
    reports: tuple[str, ...] = ANNUAL_REPORTS,
    value_column: str = "value",
    sheets: tuple[str, ...] = SPLIT_SHEETS,
) -> pd.DataFrame:
    """Rows of the given reports (default FY) and sheets (default IS, CIS) that may be an owners / non-controlling split:
    label with "지배" (or an older NCI name, NCI_LABEL_WORDS) or a NoncontrollingInterests tag. Bulk rows and XBRL rows (labels and
    sheets from the stored linkbases), with a source column; rows marked bulk_stale are dropped.
    value_column (e.g. value_prior) is read as the value column; sheets EQUITY_SPLIT_SHEETS gives the
    balance-sheet rows for owners equity."""
    columns = ["stock_code", "period_end", "statement", "rcept_no", "rcept_dt", "tag", "label", value_column,
               "bulk_stale"]
    parts = []
    for source in ("bulk", "xbrl"):
        for path in sorted(facts_dir.glob(f"facts_{source}_*.parquet")):
            part = pd.read_parquet(
                path, columns=columns, filters=[("report", "in", list(reports)), ("sheet", "in", list(sheets))]
            )
            # Choose the few rows first; only they are turned into text.
            keep = _contains(part["label"], "지배") | _contains(part["tag"], "Noncontrolling")
            # Company codes named after the owners code (NAVER 2018 계속영업이익 / 중단영업손실) for
            # _owners_from_line_sum; their labels need not say 지배.
            keep |= _contains(part["tag"], OWNERS_CODE_SUFFIX)
            keep |= _contains(part["label"], "소수주주") | _contains(part["label"], "외부주주")
            keep &= ~part["bulk_stale"].to_numpy(dtype=bool)
            chosen = _as_text(part.loc[keep, columns[:-1]])
            parts.append(chosen.rename(columns={value_column: "value"}).assign(source=source))
    if not parts:
        return pd.DataFrame(columns=[*columns[:-2], "value", "source"])
    return pd.concat(parts, ignore_index=True)


def load_annual_calc_pairs(
    facts_dir: Path, reports: tuple[str, ...] = ANNUAL_REPORTS, value_column: str = "value"
) -> pd.DataFrame:
    """Pairs of items that the XBRL calculation linkbases add into net income.

    From calc_xbrl_<year>.parquet: arcs of the given reports (default FY) with parent NET_INCOME_TAG in an income-statement
    role (DART role D3… or D4…); every pair of children of the same role (a role can also
    hold the continuing / discontinued breakdown, so pairs are checked by _owners_from_calc). The role's last digit gives
    the statement (0 consolidated, 5 separate). Each child's label and value come from the facts
    rows of the same filing and statement, per source (bulk rows not stale). Columns: source,
    stock_code, period_end, statement, rcept_no, tag_a, label_a, value_a, tag_b, label_b, value_b."""
    out_columns = ["source", "stock_code", "period_end", "statement", "rcept_no",
                   "tag_a", "label_a", "value_a", "tag_b", "label_b", "value_b"]
    parts = []
    for path in sorted(facts_dir.glob("calc_xbrl_*.parquet")):
        part = pd.read_parquet(path, filters=[("report", "in", list(reports)), ("parent", "==", NET_INCOME_TAG)])
        parts.append(_as_text(part))
    if not parts:
        return pd.DataFrame(columns=out_columns)
    arcs = pd.concat(parts, ignore_index=True)
    arcs = arcs[arcs["role"].str.fullmatch(r"D[34]\d*[05]")]
    arcs = arcs.assign(statement=np.where(arcs["role"].str.endswith("0"), "110", "120"))
    arcs = arcs.drop_duplicates(["rcept_no", "role", "child"])
    if arcs.empty:
        return pd.DataFrame(columns=out_columns)
    keys = ["stock_code", "period_end", "statement", "rcept_no", "role"]
    pairs = arcs[[*keys, "child"]].merge(arcs[[*keys, "child"]], on=keys, suffixes=("_a", "_b"))
    pairs = pairs[pairs["child_a"] < pairs["child_b"]]
    pairs = pairs.rename(columns={"child_a": "tag_a", "child_b": "tag_b"}).drop(columns="role").drop_duplicates()
    tags = sorted(set(pairs["tag_a"]) | set(pairs["tag_b"]))
    columns = ["source", "rcept_no", "statement", "tag", "label", value_column, "bulk_stale"]
    value_parts = []
    for path in sorted(facts_dir.glob("facts_*_*.parquet")):
        part = pd.read_parquet(path, columns=columns, filters=[("report", "in", list(reports)), ("tag", "in", tags)])
        part = part[~part["bulk_stale"].astype(bool)].drop(columns="bulk_stale")
        value_parts.append(_as_text(part.rename(columns={value_column: "value"})))
    if not value_parts:
        return pd.DataFrame(columns=out_columns)
    rows = pd.concat(value_parts, ignore_index=True).drop_duplicates(["source", "rcept_no", "statement", "tag"])
    out = pairs.merge(rows.rename(columns={"tag": "tag_a", "label": "label_a", "value": "value_a"}),
                      on=["rcept_no", "statement", "tag_a"])
    out = out.merge(rows.rename(columns={"tag": "tag_b", "label": "label_b", "value": "value_b"}),
                    on=["source", "rcept_no", "statement", "tag_b"])
    return out.reindex(columns=out_columns).reset_index(drop=True)


def load_annual_xbrl_rows(
    facts_dir: Path, tags: set[str], reports: tuple[str, ...] = ANNUAL_REPORTS, value_column: str = "value"
) -> pd.DataFrame:
    """Rows of the given tags and reports (default FY) from every facts_xbrl_<year>.parquet (rcept_no, rcept_dt,
    statement, tag, value)."""
    columns = ["rcept_no", "rcept_dt", "statement", "tag", value_column]
    parts = []
    for path in sorted(facts_dir.glob("facts_xbrl_*.parquet")):
        part = pd.read_parquet(
            path, columns=columns, filters=[("report", "in", list(reports)), ("tag", "in", sorted(tags))]
        )
        parts.append(_as_text(part).rename(columns={value_column: "value"}))
    if not parts:
        return pd.DataFrame(columns=[*columns[:-1], "value"])
    return pd.concat(parts, ignore_index=True)


def load_total_rows(
    facts_dir: Path, reports: tuple[str, ...] = ANNUAL_REPORTS, value_column: str = "value"
) -> pd.DataFrame:
    """Rows of the given reports whose label names a total (TOTAL_LABELS, in the TOTAL_LABEL_SHEETS of
    that total), bulk and XBRL, without bulk_stale rows. value_column is read as the value column.
    Columns: source, stock_code, period_end, statement, rcept_no, sheet, total (a TOTAL_LABELS name), value."""
    columns = ["stock_code", "period_end", "statement", "rcept_no", "sheet", "label", value_column, "bulk_stale"]
    out_columns = ["source", "stock_code", "period_end", "statement", "rcept_no", "sheet", "total", "value"]
    sheets = sorted({sheet for names in TOTAL_LABEL_SHEETS.values() for sheet in names})
    parts = []
    for source in ("bulk", "xbrl"):
        for path in sorted(facts_dir.glob(f"facts_{source}_*.parquet")):
            part = pd.read_parquet(
                path, columns=columns, filters=[("report", "in", list(reports)), ("sheet", "in", sheets)]
            )
            part = part[~part["bulk_stale"].to_numpy(dtype=bool)]
            label = part["label"]
            if isinstance(label.dtype, pd.CategoricalDtype):  # each distinct label is matched once
                names = _label_text(pd.Series(label.cat.categories.astype(str)))
                found = {name: np.append(names.str.fullmatch(pattern).to_numpy(dtype=bool), False)
                         [label.cat.codes.to_numpy()] for name, pattern in TOTAL_LABELS.items()}
            else:
                text = _label_text(label)
                found = {name: text.str.fullmatch(pattern).to_numpy(dtype=bool) for name, pattern in TOTAL_LABELS.items()}
            sheet = part["sheet"].astype(str).to_numpy()
            for name, hit in found.items():
                chosen = part.loc[hit & np.isin(sheet, TOTAL_LABEL_SHEETS[name]), columns[:5] + [value_column]]
                parts.append(_as_text(chosen).rename(columns={value_column: "value"}).assign(source=source, total=name))
    if not parts:
        return pd.DataFrame(columns=out_columns)
    return pd.concat(parts, ignore_index=True).reindex(columns=out_columns)


def _label_totals(
    total_rows: pd.DataFrame | None, key: pd.DataFrame, source: np.ndarray, factor: np.ndarray, total: str
) -> np.ndarray:
    """Per key row: the one distinct value (unit-corrected) of total in the filing's own source, else NaN.
    A cash flow line within TOTAL_ROUNDING_TOLERANCE of an income-statement line of the same filing is
    dropped, so rounding (009540 2020 H1 comparative: 1,000 won) leaves one value; a larger difference
    (109070 writes the separate net loss positive in the income statement) still leaves none."""
    out = np.full(len(key), np.nan)
    if total_rows is None or total_rows.empty:
        return out
    rows = _label_total_rows(total_rows, key, source, total)
    if rows.empty:
        return out
    rows = rows.assign(value=rows["value"].to_numpy(dtype="float64") / factor[rows["_pos"].to_numpy()])
    found = rows.groupby("_pos")["value"].agg(["nunique", "first"])
    found = found[found["nunique"].eq(1)]
    out[found.index.to_numpy()] = found["first"].to_numpy()
    return out


def _rounded_cash_flow_lines(rows: pd.DataFrame, differing_only: bool = False) -> pd.Series:
    """Per row of rows (matched total rows with _pos and value): a cash flow line whose value is within
    TOTAL_ROUNDING_TOLERANCE of an income-statement line of the same filing (with differing_only, and
    not equal to it)."""
    out = pd.Series(False, index=rows.index)
    if "sheet" not in rows or rows.empty:
        return out
    cash_flow = rows["sheet"].astype(str).eq("CF")
    pairs = rows[cash_flow].reset_index().merge(rows.loc[~cash_flow, ["_pos", "value"]], on="_pos",
                                                suffixes=("", "_statement"))
    difference = (pairs["value"] - pairs["value_statement"]).abs()
    close = difference.le(TOTAL_ROUNDING_TOLERANCE)
    if differing_only:
        close &= difference.gt(0.0)
    out.loc[pairs.loc[close, "index"].unique()] = True
    return out


def _label_total_rows(total_rows: pd.DataFrame, key: pd.DataFrame, source: np.ndarray, total: str) -> pd.DataFrame:
    """total_rows of total matched to key positions (_pos) in each filing's own source, with values;
    cash flow lines that only round an income-statement line of the filing are dropped."""
    positions = key.assign(_pos=np.arange(len(key)), source=source)[np.asarray(source) != ""]
    rows = total_rows[total_rows["total"].eq(total)].merge(
        positions, on=["stock_code", "period_end", "statement", "rcept_no", "source"])
    rows = rows[rows["value"].notna()]
    return rows[~_rounded_cash_flow_lines(rows)]


def _cash_flow_total_rounded(total_rows: pd.DataFrame | None, key: pd.DataFrame, source: np.ndarray) -> np.ndarray:
    """Per key row: a net income cash flow line differing from the income statement was dropped as
    rounding (diagnostic of _label_total_rows)."""
    out = np.zeros(len(key), dtype=bool)
    if total_rows is None or total_rows.empty:
        return out
    positions = key.assign(_pos=np.arange(len(key)), source=source)[np.asarray(source) != ""]
    rows = total_rows[total_rows["total"].eq("net_income")].merge(
        positions, on=["stock_code", "period_end", "statement", "rcept_no", "source"])
    rows = rows[rows["value"].notna()]
    out[rows.loc[_rounded_cash_flow_lines(rows, differing_only=True), "_pos"].to_numpy(dtype="int64")] = True
    return out


def _label_source(total_rows: pd.DataFrame | None, key: pd.DataFrame) -> np.ndarray:
    """Per key row: the one source ("bulk" or "xbrl") with total rows (any TOTAL_LABELS name) of the
    filing, else ""."""
    out = np.full(len(key), "", dtype=object)
    if total_rows is None or total_rows.empty:
        return out
    positions = key.assign(_pos=np.arange(len(key)))
    rows = total_rows.merge(positions, on=["stock_code", "period_end", "statement", "rcept_no"])
    found = rows.groupby("_pos")["source"].agg(["nunique", "first"])
    found = found[found["nunique"].eq(1)]
    out[found.index.to_numpy()] = found["first"].to_numpy()
    return out


def _subtraction_nci(
    rows: pd.DataFrame, key: pd.DataFrame, source: np.ndarray, factor: np.ndarray,
    standard: np.ndarray, standard_names_other: np.ndarray,
) -> np.ndarray:
    """Per key row: the one distinct non-controlling value for owners = total - NCI, else NaN.

    Candidates: the standard NCI item (standard, unit-corrected; not where its own label names another
    item, standard_names_other) and the split rows (of the filing's own source) labelled
    non-controlling, or with a Noncontrolling tag and no label naming another item. Comprehensive income
    lines (포괄 in the label, ComprehensiveIncome in the tag) and liability lines (부채 or 채무 in the label,
    Liabilit in the code: 비지배지분부채 is a liability, not equity) are not candidates. Used for owners equity only: net income
    - NCI profit differed from the filed owners value in 1.4% of filings that file all three standard
    values (2026-12-25 holdout), total equity - NCI in 0.06%."""
    out = np.full(len(key), np.nan)
    standard = np.where(standard_names_other, np.nan, np.asarray(standard, dtype="float64"))
    found = [pd.DataFrame({"_pos": np.flatnonzero(np.isfinite(standard)), "value": standard[np.isfinite(standard)]})]
    if rows is not None and not rows.empty:
        if "source" not in rows:
            rows = rows.assign(source="bulk")
        positions = key.assign(_pos=np.arange(len(key)), source=source)[np.asarray(source) != ""]
        rows = rows.merge(positions, on=["stock_code", "period_end", "statement", "rcept_no", "source"])
        label = _label_text(rows["label"])
        tag = rows["tag"].astype(str)
        nci = label.str.contains(NCI_LABEL_WORDS) | (tag.str.contains("Noncontrolling") & ~_is_other_than_nci_label(label))
        # 019570 2022 filed 비지배지분(유동) under a current-liabilities code: the code can be the only sign.
        nci &= (~label.str.contains("포괄|부채|채무") & ~tag.str.contains("ComprehensiveIncome|Liabilit")
                & rows["value"].notna())
        rows = rows[nci.to_numpy()]
        found.append(pd.DataFrame({
            "_pos": rows["_pos"].to_numpy(dtype="int64"),
            "value": rows["value"].to_numpy(dtype="float64") / factor[rows["_pos"].to_numpy(dtype="int64")],
        }))
    found = pd.concat(found, ignore_index=True)
    if found.empty:
        return out
    found = found.groupby("_pos")["value"].agg(["nunique", "first"])
    found = found[found["nunique"].eq(1)]
    out[found.index.to_numpy(dtype="int64")] = found["first"].to_numpy()
    return out


def _filing_days(frame: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """(earliest, latest) of a filing's two dates: the date in its rcept_no and rcept_dt. They
    differ by a day or so for a few filings; comparing earliest of the later filing with latest
    of the earlier one keeps "filed before" strict. A filing without an 8-digit date is NaN
    (never used)."""
    prefix = frame["rcept_no"].fillna("").astype(str).str[:8]
    prefix = prefix.where(prefix.str.fullmatch(r"\d{8}"))
    if "rcept_dt" not in frame:
        return prefix, prefix
    day = frame["rcept_dt"].fillna("").astype(str).str.replace(r"\D", "", regex=True).str[:8]
    day = day.where(day.str.fullmatch(r"\d{8}"), prefix)
    prefix = prefix.fillna(day)
    return prefix.where(prefix <= day, day), prefix.where(prefix >= day, day)


def _label_text(label: pd.Series) -> pd.Series:
    """Labels without whitespace, so "비 지배지분" reads as 비지배 (DATA-035)."""
    return label.fillna("").astype(str).str.replace(r"\s", "", regex=True)


def _is_nci(label: pd.Series, tag: pd.Series) -> pd.Series:
    return _label_text(label).str.contains(NCI_LABEL_WORDS) | tag.astype(str).str.contains("Noncontrolling")


def _split_candidates(
    split_rows: pd.DataFrame, key: pd.DataFrame, source: np.ndarray, factor: np.ndarray
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(owners-labelled rows, non-controlling rows) of each event's own source, columns _pos, tag, value
    (unit-corrected, non-missing, distinct)."""
    empty = pd.DataFrame(columns=["_pos", "tag", "value"])
    if split_rows.empty:
        return empty, empty
    if "source" not in split_rows:
        split_rows = split_rows.assign(source="bulk")
    positions = key.assign(_pos=np.arange(len(key)), source=source)[np.asarray(source) != ""]
    rows = split_rows.merge(positions, on=["stock_code", "period_end", "statement", "rcept_no", "source"])
    if rows.empty:
        return empty, empty
    rows["value"] = rows["value"].to_numpy(dtype="float64") / factor[rows["_pos"].to_numpy()]
    label = rows["label"].fillna("").astype(str)
    tag = rows["tag"].astype(str)
    is_nci = _is_nci(label, tag)
    is_owner = _is_owner_label(label) & ~tag.str.startswith("ifrs-full_ComprehensiveIncome")
    nci = rows.loc[is_nci & rows["value"].notna(), ["_pos", "tag", "value"]].drop_duplicates()
    owner = rows.loc[is_owner & rows["value"].notna(), ["_pos", "tag", "value"]].drop_duplicates()
    return owner, nci


def _is_owner_label(label: pd.Series) -> pd.Series:
    label = _label_text(label)
    return label.str.contains("지배") & ~label.str.contains(NCI_LABEL) & label.str.contains(OWNERS_LABEL_WORDS)


def _tag_has_owner_label(facts: pd.DataFrame, key: pd.DataFrame, source: np.ndarray, tag: str) -> np.ndarray:
    """Per key row: a row of tag from the filing's own source (bulk not stale, or XBRL) carries an
    owners label. Facts without a label column count as unlabelled."""
    return _tag_label_on_own_source(facts, key, source, tag, _is_owner_label)


def _is_other_than_nci_label(label: pd.Series) -> pd.Series:
    """A label that names another item: not empty and without 비지배 / 소수주주 / 외부주주 (spaces ignored;
    the older names of non-controlling interests appear on the NCI item in 2010s filings)."""
    label = _label_text(label)
    return label.ne("") & ~label.str.contains(NCI_LABEL_WORDS)


def _tag_label_on_own_source(
    facts: pd.DataFrame, key: pd.DataFrame, source: np.ndarray, tag: str, label_test: Callable[[pd.Series], pd.Series]
) -> np.ndarray:
    """Per key row: a row of tag from the filing's own source (bulk not stale, or XBRL) has a label
    passing label_test. Facts without a label column: False everywhere."""
    out = np.zeros(len(key), dtype=bool)
    if "label" not in facts.columns:
        return out
    rows = facts[facts["tag"].eq(tag) & label_test(facts["label"])]
    positions = key.assign(_pos=np.arange(len(key)), _source=source)
    bulk = rows[rows["source"].eq("bulk") & ~rows["bulk_stale"].astype(bool)]
    hit_bulk = positions[positions["_source"].eq("bulk")].merge(
        bulk[["stock_code", "period_end", "statement", "rcept_no"]].drop_duplicates(),
        on=["stock_code", "period_end", "statement", "rcept_no"])
    hit_xbrl = positions[positions["_source"].eq("xbrl")].merge(
        rows.loc[rows["source"].eq("xbrl"), ["rcept_no", "statement"]].drop_duplicates(), on=["rcept_no", "statement"])
    out[hit_bulk["_pos"].to_numpy(dtype="int64")] = True
    out[hit_xbrl["_pos"].to_numpy(dtype="int64")] = True
    return out


def _owners_from_split(
    split_rows: pd.DataFrame,
    key: pd.DataFrame,
    source: np.ndarray,
    factor: np.ndarray,
    net_income: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, pd.DataFrame]:
    """(owners value or NaN, has a non-zero non-controlling row) per event position, and the
    identity-checked code pairs (_pos, tag_owner, tag_nci).

    An event is matched with the split rows of its own source ("bulk" or "xbrl"; rows without
    a source column count as bulk). A value is taken when exactly one distinct owners-labelled
    value plus some non-controlling-labelled value equals the filing's net income within
    SPLIT_TOLERANCE."""
    n = len(key)
    owners = np.full(n, np.nan)
    has_nci = np.zeros(n, dtype=bool)
    no_pairs = pd.DataFrame(columns=["_pos", "tag_owner", "tag_nci"])
    owner, nci = _split_candidates(split_rows, key, source, factor)
    if owner.empty and nci.empty:
        return owners, has_nci, no_pairs
    has_nci[nci.loc[nci["value"].ne(0.0), "_pos"].to_numpy()] = True
    pairs = owner.merge(nci, on="_pos", suffixes=("_owner", "_nci"))
    total = net_income[pairs["_pos"].to_numpy()]
    pairs = pairs[np.abs(pairs["value_owner"] + pairs["value_nci"] - total) <= SPLIT_TOLERANCE]
    found = pairs.groupby("_pos")["value_owner"].agg(["nunique", "first"])
    found = found[found["nunique"].eq(1)]
    owners[found.index.to_numpy()] = found["first"].to_numpy()
    return owners, has_nci, pairs[["_pos", "tag_owner", "tag_nci"]].drop_duplicates()


def _owners_from_calc(
    calc_pairs: pd.DataFrame,
    key: pd.DataFrame,
    source: np.ndarray,
    factor: np.ndarray,
    net_income: np.ndarray,
) -> np.ndarray:
    """Owners value or NaN per event position from load_annual_calc_pairs: in a breakdown of
    net income where one item is non-controlling (label "비지배" or a
    NoncontrollingInterests tag) and the other is not, the other item is the owners' share when
    the two add up to the filing's net income within SPLIT_TOLERANCE; exactly one distinct
    value is required. Values come from the event's own source."""
    n = len(key)
    owners = np.full(n, np.nan)
    if calc_pairs.empty:
        return owners
    positions = key.assign(_pos=np.arange(n), source=source)[np.asarray(source) != ""]
    rows = calc_pairs.merge(positions, on=["stock_code", "period_end", "statement", "rcept_no", "source"])
    if rows.empty:
        return owners
    nci_a = _is_nci(rows["label_a"], rows["tag_a"]).to_numpy()
    nci_b = _is_nci(rows["label_b"], rows["tag_b"]).to_numpy()
    rows = rows[nci_a != nci_b].assign(_a_is_nci=nci_a[nci_a != nci_b])
    scale = factor[rows["_pos"].to_numpy()]
    value_a = rows["value_a"].to_numpy(dtype="float64") / scale
    value_b = rows["value_b"].to_numpy(dtype="float64") / scale
    owner = np.where(rows["_a_is_nci"].to_numpy(), value_b, value_a)
    ok = np.abs(value_a + value_b - net_income[rows["_pos"].to_numpy()]) <= SPLIT_TOLERANCE
    found = pd.DataFrame({"_pos": rows["_pos"].to_numpy()[ok], "value": owner[ok]})
    found = found.groupby("_pos")["value"].agg(["nunique", "first"])
    found = found[found["nunique"].eq(1)]
    owners[found.index.to_numpy()] = found["first"].to_numpy()
    return owners


def _owners_from_line_sum(
    split_rows: pd.DataFrame,
    key: pd.DataFrame,
    source: np.ndarray,
    factor: np.ndarray,
    net_income: np.ndarray,
) -> np.ndarray:
    """Owners value or NaN per event position: the sum of the filing's owners lines when that sum plus
    or minus its one non-controlling value equals net income within SPLIT_TOLERANCE.

    Owners lines: codes named like the owners code (OWNERS_CODE_SUFFIX, any label) and owners-labelled
    lines, each code once. NAVER 2018 split the owners' share into 계속영업이익 and 중단영업손실 under
    such codes; 후성 2017 labelled it 계속영업당기순이익. Minus: 한미사이언스 2021 wrote its NCI loss
    (비지배주주지분순손실) as a positive number. The sign comes from the identity, never from a label
    (NAVER's 중단영업손실 line is a profit). Comprehensive-income lines are neither. A code with two values,
    or a filing with more than one distinct non-controlling value, fills nothing; a line counted twice
    under two codes breaks the identity."""
    n = len(key)
    owners = np.full(n, np.nan)
    if split_rows.empty:
        return owners
    if "source" not in split_rows:
        split_rows = split_rows.assign(source="bulk")
    positions = key.assign(_pos=np.arange(n), source=source)[np.asarray(source) != ""]
    rows = split_rows.merge(positions, on=["stock_code", "period_end", "statement", "rcept_no", "source"])
    if rows.empty:
        return owners
    rows["value"] = rows["value"].to_numpy(dtype="float64") / factor[rows["_pos"].to_numpy()]
    rows = rows[rows["value"].notna()].reset_index(drop=True)
    label = _label_text(rows["label"])
    tag = rows["tag"].astype(str)
    comprehensive = label.str.contains("포괄") | tag.str.contains("ComprehensiveIncome")
    is_nci = _is_nci(rows["label"], tag) & ~comprehensive
    is_owner = (tag.str.endswith(OWNERS_CODE_SUFFIX) | _is_owner_label(rows["label"])) & ~comprehensive & ~is_nci
    owner = rows.loc[is_owner, ["_pos", "tag", "value"]].drop_duplicates()
    nci = rows.loc[is_nci, ["_pos", "value"]].drop_duplicates()
    if owner.empty or nci.empty:
        return owners
    sums = owner.groupby("_pos").agg(total=("value", "sum"), lines=("tag", "size"), codes=("tag", "nunique"))
    sums = sums[sums["lines"].eq(sums["codes"])]
    single = nci.groupby("_pos")["value"].agg(["nunique", "first"])
    single = single[single["nunique"].eq(1)]
    both = sums.join(single, how="inner")
    if both.empty:
        return owners
    pos = both.index.to_numpy(dtype="int64")
    total = net_income[pos]
    owners_sum = both["total"].to_numpy(dtype="float64")
    nci_value = both["first"].to_numpy(dtype="float64")
    fits = ((np.abs(owners_sum + nci_value - total) <= SPLIT_TOLERANCE)
            | (np.abs(owners_sum - nci_value - total) <= SPLIT_TOLERANCE))
    owners[pos[fits]] = owners_sum[fits]
    return owners


def _owners_from_prior_codes(
    pairs: pd.DataFrame,
    split_rows: pd.DataFrame,
    key: pd.DataFrame,
    targets: np.ndarray,
    xbrl_rows: pd.DataFrame,
    factor: np.ndarray,
    net_income: np.ndarray,
) -> np.ndarray:
    """Owners value or NaN per event position, for target events (values from XBRL, which has no
    labels): the owners / non-controlling code pairs that passed the split identity in an
    earlier filing (bulk, or XBRL with labels) of the same company and statement (filed on an earlier day) are looked
    up in this filing's XBRL; the identity must hold again, with exactly one distinct value.
    The standard owners tag is not learned: a filing that has it is filled already."""
    n = len(key)
    owners = np.full(n, np.nan)
    if pairs.empty or not targets.any() or xbrl_rows.empty:
        return owners
    source_day = split_rows.drop_duplicates("rcept_no")
    source_day = pd.Series(_filing_days(source_day)[1].to_numpy(), index=source_day["rcept_no"].to_numpy())
    positions = pairs["_pos"].to_numpy(dtype="int64")
    learned = pd.DataFrame({
        "stock_code": key["stock_code"].to_numpy()[positions],
        "statement": key["statement"].to_numpy()[positions],
        "source_day": key["rcept_no"].map(source_day).to_numpy()[positions],
        "tag_owner": pairs["tag_owner"].to_numpy(),
        "tag_nci": pairs["tag_nci"].to_numpy(),
    })
    learned = learned[learned["tag_owner"].ne(OWNERS_NET_INCOME_TAG) & learned["source_day"].notna()]
    rows = xbrl_rows.drop_duplicates(["rcept_no", "statement", "tag"])
    target_day = rows.drop_duplicates("rcept_no")
    target_day = pd.Series(_filing_days(target_day)[0].to_numpy(), index=target_day["rcept_no"].to_numpy())
    wanted = key.assign(_pos=np.arange(n))[targets]
    wanted = wanted.assign(target_day=wanted["rcept_no"].map(target_day)).dropna(subset=["target_day"])
    cand = wanted.merge(learned.drop_duplicates(), on=["stock_code", "statement"])
    cand = cand[cand["source_day"] < cand["target_day"]]
    values = rows[["rcept_no", "statement", "tag", "value"]]
    for side in ("owner", "nci"):
        cand = cand.merge(values.rename(columns={"tag": f"tag_{side}", "value": f"value_{side}"}),
                          on=["rcept_no", "statement", f"tag_{side}"])
    if cand.empty:
        return owners
    scale = factor[cand["_pos"].to_numpy()]
    owner_value = cand["value_owner"].to_numpy(dtype="float64") / scale
    nci_value = cand["value_nci"].to_numpy(dtype="float64") / scale
    total = net_income[cand["_pos"].to_numpy()]
    ok = np.abs(owner_value + nci_value - total) <= SPLIT_TOLERANCE
    found = pd.DataFrame({"_pos": cand["_pos"].to_numpy()[ok], "value": owner_value[ok]})
    found = found.groupby("_pos")["value"].agg(["nunique", "first"])
    found = found[found["nunique"].eq(1)]
    owners[found.index.to_numpy()] = found["first"].to_numpy()
    return owners


def source_values(
    key: pd.DataFrame, facts: pd.DataFrame, tags: list[str], value_column: str, source: np.ndarray | None = None,
    comparative_column: str | None = None,
) -> tuple[pd.DataFrame, np.ndarray]:
    """(values per key row and tag, source per row). A filing takes all its values from one source:
    the bulk rows of the same company, period, statement and filing number (bulk rows belong to the
    final filing; bulk_stale rows are not used), else the XBRL rows of the same filing number and
    statement. With source given, that source is used for every row.

    comparative_column (when source is not given): a filing whose bulk rows of the flow tags have no
    value in that column while its XBRL rows of them have one reads XBRL instead. Some bulk files
    leave the income statement's whole comparative column empty (000210 2024 H1: 0 of 7 rows) where
    the XBRL of the same filing has it; balance-sheet rows keep their prior year-end, so stock tags
    (as in attach_filing_facts: in a bulk balance sheet anywhere; XBRL rows mostly have no sheet) are
    not looked at. One source keeps the value, three-month and comparative columns alike."""
    bulk = facts[facts["source"].eq("bulk") & ~facts["bulk_stale"].astype(bool)]
    xbrl = facts[facts["source"].eq("xbrl")]
    bulk_keys = ["stock_code", "period_end", "statement", "rcept_no"]
    bulk_index = pd.MultiIndex.from_frame(key[bulk_keys])
    xbrl_index = pd.MultiIndex.from_frame(key[["rcept_no", "statement"]])
    bulk_wide = bulk.pivot_table(index=bulk_keys, columns="tag", values=value_column, aggfunc="first")
    xbrl_wide = xbrl.pivot_table(index=["rcept_no", "statement"], columns="tag", values=value_column,
                                 aggfunc="first")
    from_bulk = bulk_wide.reindex(bulk_index).reindex(columns=tags)
    from_xbrl = xbrl_wide.reindex(xbrl_index).reindex(columns=tags)
    if source is None:
        has_bulk = from_bulk.notna().any(axis=1).to_numpy()
        has_xbrl = from_xbrl.notna().any(axis=1).to_numpy()
        source = np.where(has_bulk, "bulk", np.where(has_xbrl, "xbrl", ""))
        if comparative_column is not None:
            sheets = facts[facts["source"].eq("bulk") & facts["sheet"].ne("")]
            stock_tags = set(sheets.loc[~sheets["sheet"].isin(FLOW_SHEETS), "tag"])
            flow = [tag for tag in tags if tag not in stock_tags]

            def has_comparative(rows: pd.DataFrame, index_columns: list[str], index: pd.MultiIndex) -> np.ndarray:
                rows = rows[rows["tag"].isin(flow) & rows[comparative_column].notna()]
                present = pd.Index(pd.MultiIndex.from_frame(rows[index_columns].astype(str)).unique())
                return index.isin(present)

            bulk_comparative = has_comparative(bulk, bulk_keys, bulk_index)
            xbrl_comparative = has_comparative(xbrl, ["rcept_no", "statement"], xbrl_index)
            source = np.where(has_bulk & ~bulk_comparative & xbrl_comparative, "xbrl", source)
    values = np.where(
        (source == "bulk")[:, None],
        from_bulk.to_numpy(dtype="float64"),
        np.where((source == "xbrl")[:, None], from_xbrl.to_numpy(dtype="float64"), np.nan),
    )
    return pd.DataFrame(values, columns=tags), source


# [첨부정정] and [첨부추가] re-file attached documents, not the financial-statement XBRL, so the facts
# table has no rows under their receipt number (DATA-047).
ATTACHMENT_FILING_PREFIX = "[첨부"
SUBSTITUTE_MIN_TOTALS = 2  # totals compared before an earlier version's facts are used


def attachment_fact_receipts(
    key: pd.DataFrame, reference: np.ndarray, facts: pd.DataFrame, versions: pd.DataFrame
) -> tuple[np.ndarray, dict[str, int]]:
    """Receipt number to read each key row's facts from (DATA-047).

    A filing whose report name starts with ATTACHMENT_FILING_PREFIX and that has no fact rows of its
    own reads the latest earlier version of the same company and period that has fact rows, if that
    version's UNIT_CHECK_TAGS totals (divided by its unit factor) equal reference (the filing's own
    values) wherever both exist, with at least SUBSTITUTE_MIN_TOTALS compared. The earlier version was
    published first, so its values were known when the attachment filing appeared. Every other row
    keeps its own number.

    key: stock_code, period_end, statement, rcept_no (as for attach_filing_facts). versions:
    corp_code, period_ym, rcept_no, report_nm, version (dart_xbrl.annual_filing_versions or
    quarter_filing_versions, or both concatenated)."""
    receipts = key["rcept_no"].astype(str).to_numpy(dtype=object).copy()
    versions = versions[["corp_code", "period_ym", "rcept_no", "report_nm", "version"]].astype(
        {"rcept_no": str, "report_nm": str})
    # Version numbers are counted per report kind; a period can have both an annual and a half-year
    # report (a company that changed its fiscal year), so the kind is part of the match.
    versions["_kind"] = versions["report_nm"].str.extract(r"(사업|반기|분기)보고서", expand=False).fillna("")
    attachment = versions[versions["report_nm"].str.startswith(ATTACHMENT_FILING_PREFIX)]
    stats = {"attachment_rows": 0, "without_facts": 0, "read_from_earlier_version": 0, "totals_differ": 0}
    rows = np.flatnonzero(pd.Series(receipts).isin(set(attachment["rcept_no"])).to_numpy())
    stats["attachment_rows"] = len(rows)
    if not len(rows):
        return receipts, stats
    tags = list(UNIT_CHECK_TAGS.values())
    facts = facts[facts["tag"].isin(tags)]
    _, own_source = source_values(key.iloc[rows].reset_index(drop=True), facts, tags, "value")
    rows = rows[own_source == ""]
    stats["without_facts"] = len(rows)
    earlier = attachment.merge(versions, on=["corp_code", "period_ym", "_kind"], suffixes=("", "_earlier"))
    earlier = earlier[earlier["version_earlier"] < earlier["version"]].sort_values(
        ["rcept_no", "version_earlier"], ascending=[True, False], kind="mergesort")
    earlier["rank"] = earlier.groupby("rcept_no").cumcount()
    facts = facts[facts["rcept_no"].astype(str).isin(set(earlier["rcept_no_earlier"]))]
    reference = np.asarray(reference, dtype="float64")
    differ = np.zeros(len(receipts), dtype=bool)
    for rank in range(int(earlier["rank"].max()) + 1 if len(earlier) else 0):
        if not len(rows):
            break
        candidate = earlier[earlier["rank"].eq(rank)].set_index("rcept_no")["rcept_no_earlier"]
        trial = pd.Series(receipts[rows]).map(candidate)
        tried = rows[trial.notna().to_numpy()]
        if not len(tried):
            break
        trial_key = key.iloc[tried].reset_index(drop=True).assign(rcept_no=trial.dropna().to_numpy())
        values, source = source_values(trial_key, facts, tags, "value")
        observed = values[tags].to_numpy(dtype="float64")
        observed = observed / unit_scale_factors(observed, reference[tried])[:, None]
        both = np.isfinite(observed) & np.isfinite(reference[tried])
        same = np.abs(observed - reference[tried]) <= SPLIT_TOLERANCE
        match = (source != "") & (both.sum(axis=1) >= SUBSTITUTE_MIN_TOTALS) & (same | ~both).all(axis=1)
        differ[tried[(source != "") & ~match]] = True
        receipts[tried[match]] = trial_key["rcept_no"].to_numpy()[match]
        # Only the latest earlier version with fact rows is compared; a mismatch leaves the row as it was.
        rows = np.setdiff1d(rows, tried[source != ""])
    stats["read_from_earlier_version"] = int(np.sum(receipts != key["rcept_no"].astype(str).to_numpy(dtype=object)))
    stats["totals_differ"] = int(differ.sum())
    return receipts, stats

# DATA-049: owners / NCI net income codes holding each other's value. Orientation per filing:
ORIENT_AS_FILED, ORIENT_SWAPPED, ORIENT_CODES, ORIENT_UNKNOWN = 0, 1, 2, 3


def _clearly_closer(a: np.ndarray, b: np.ndarray, target: np.ndarray) -> np.ndarray:
    """+1 where a is clearly closer to target (under half b's distance), -1 where b is, else 0."""
    da, db = np.abs(a - target), np.abs(b - target)
    return np.where(da < db / 2, 1, np.where(db < da / 2, -1, 0))


def _owners_code_orientation(
    facts: pd.DataFrame, key: pd.DataFrame, source: np.ndarray, factor: np.ndarray, column: pd.DataFrame
) -> tuple[np.ndarray, dict[str, object]]:
    """How to read each filing's owners and NCI net income codes (DATA-049), from evidence filed by then.

    ORIENT_SWAPPED (the NCI code holds the owners' share, and the owners code the NCI share):
    1. the NCI equity item is 0 at the period end and the prior period end (present, not missing), and
       in the column being attached (column: its unit-corrected values) the owners code is 0 and the
       NCI code equals net income; or
    2. one code's label names the other share (owners code labelled 비지배 etc., or NCI code labelled
       as the owners' share), and two pieces of evidence both clearly favour reading by label: the
       filing's NCI equity / total equity, and the NCI profit / net income of the company's latest
       earlier annual report (same statement, filed earlier, no such label conflict, owners + NCI =
       net income). "Clearly": the NCI share of profit under one reading is under half the other
       reading's distance to the evidence (_clearly_closer).
    ORIENT_CODES: a label conflict where both pieces favour the codes, or NCI equity 0 at both ends
    with the NCI code 0 and the owners code equal to net income (in column). ORIENT_UNKNOWN: any other
    label conflict (owners net income stays missing; no other owners rule may fill it). The label
    evidence is read from the "value" column whatever column is being attached, so the comparative call
    reads a label conflict the same way. Equal NCI / owners ratios cannot tell the readings apart."""
    n = len(key)
    out = np.full(n, ORIENT_AS_FILED)
    stats: dict[str, object] = {"label_conflicts": 0, "swapped": 0, "codes_kept": 0, "unknown": 0, "examples": []}
    tags = [OWNERS_NET_INCOME_TAG, NCI_PROFIT_TAG, NET_INCOME_TAG, NCI_EQUITY_TAG, EQUITY_TAG]
    tags = [tag for tag in tags if tag in set(facts["tag"])]
    if OWNERS_NET_INCOME_TAG not in tags or NCI_PROFIT_TAG not in tags or not n:
        return out, stats
    now, _ = source_values(key, facts[facts["tag"].isin(tags)], tags, "value", source)
    now = now.reindex(columns=[OWNERS_NET_INCOME_TAG, NCI_PROFIT_TAG, NET_INCOME_TAG, NCI_EQUITY_TAG, EQUITY_TAG])
    now = now.div(factor, axis=0)
    if "value_prior" in facts.columns and NCI_EQUITY_TAG in tags:
        prior_nci, _ = source_values(key, facts[facts["tag"].eq(NCI_EQUITY_TAG)], [NCI_EQUITY_TAG], "value_prior", source)
        prior_nci = prior_nci[NCI_EQUITY_TAG].to_numpy(dtype="float64") / factor
    else:
        prior_nci = np.full(n, np.nan)
    owners, nci, income = (now[tag].to_numpy(dtype="float64") for tag in (OWNERS_NET_INCOME_TAG, NCI_PROFIT_TAG, NET_INCOME_TAG))
    nci_equity, equity = now[NCI_EQUITY_TAG].to_numpy(dtype="float64"), now[EQUITY_TAG].to_numpy(dtype="float64")
    zero_nci = (nci_equity == 0.0) & (prior_nci == 0.0)
    near = lambda a, b: np.abs(a - b) <= SPLIT_TOLERANCE  # noqa: E731
    c_owners, c_nci, c_income = (column[tag].to_numpy(dtype="float64")
                                 for tag in (OWNERS_NET_INCOME_TAG, NCI_PROFIT_TAG, NET_INCOME_TAG))
    swapped_zero = zero_nci & near(c_owners, 0.0) & near(c_nci, c_income) & ~near(c_income, 0.0)
    codes_zero = zero_nci & near(c_nci, 0.0) & near(c_owners, c_income) & ~near(c_income, 0.0)
    nci_named = lambda label: _label_text(label).str.contains(NCI_LABEL_WORDS)  # noqa: E731
    conflict = (_tag_label_on_own_source(facts, key, source, OWNERS_NET_INCOME_TAG, nci_named)
                | _tag_label_on_own_source(facts, key, source, NCI_PROFIT_TAG, _is_owner_label))
    out[swapped_zero] = ORIENT_SWAPPED
    rest = np.flatnonzero(conflict & ~swapped_zero)
    out[rest[codes_zero[rest]]] = ORIENT_CODES
    rest = rest[~codes_zero[rest]]
    if len(rest):
        with np.errstate(divide="ignore", invalid="ignore"):
            code_share, label_share = nci / income, owners / income
            by_equity = _clearly_closer(label_share, code_share, nci_equity / equity)
        earlier = _earlier_nci_share(facts, key.iloc[rest], nci_named)
        by_history = _clearly_closer(label_share[rest], code_share[rest], earlier)
        by_equity = by_equity[rest]
        out[rest] = np.where((by_equity == 1) & (by_history == 1), ORIENT_SWAPPED,
                             np.where((by_equity == -1) & (by_history == -1), ORIENT_CODES, ORIENT_UNKNOWN))
    stats["label_conflicts"] = int(conflict.sum())
    for name, code in (("swapped", ORIENT_SWAPPED), ("codes_kept", ORIENT_CODES), ("unknown", ORIENT_UNKNOWN)):
        stats[name] = int((out == code).sum())
    stats["examples"] = (key.loc[out != ORIENT_AS_FILED, ["stock_code", "period_end", "statement", "rcept_no"]]
                         .assign(orientation=out[out != ORIENT_AS_FILED]).head(20).to_dict("records"))
    return out, stats


def _earlier_nci_share(facts: pd.DataFrame, key: pd.DataFrame, nci_named) -> np.ndarray:
    """Per key row: NCI profit / net income of the company's latest annual report (report FY) of the
    same statement filed before the key filing, whose owners and NCI codes carry no conflicting label
    and add up to net income (1 won); NaN if none or if facts has no report column."""
    out = np.full(len(key), np.nan)
    if "report" not in facts.columns:
        return out
    tags = [OWNERS_NET_INCOME_TAG, NCI_PROFIT_TAG, NET_INCOME_TAG]
    rows = facts[facts["tag"].isin(tags) & facts["report"].astype(str).eq("FY")
                 & facts["stock_code"].astype(str).isin(set(key["stock_code"].astype(str)))]
    rows = rows[~(rows["source"].eq("bulk") & rows["bulk_stale"].astype(bool))]
    if rows.empty:
        return out
    rows = rows.assign(stock_code=rows["stock_code"].astype(str), statement=rows["statement"].astype(str),
                       rcept_no=rows["rcept_no"].astype(str), label=rows["label"].fillna("").astype(str))
    bad = ((rows["tag"].eq(OWNERS_NET_INCOME_TAG) & nci_named(rows["label"]))
           | (rows["tag"].eq(NCI_PROFIT_TAG) & _is_owner_label(rows["label"])))
    group = ["stock_code", "statement", "rcept_no", "source"]
    bad_filings = set(map(tuple, rows.loc[bad, group].drop_duplicates().to_numpy()))
    wide = rows.pivot_table(index=group, columns="tag", values="value", aggfunc="first").reindex(columns=tags).reset_index()
    wide = wide[[tuple(row) not in bad_filings for row in wide[group].to_numpy()]]
    total = wide[NET_INCOME_TAG]
    wide = wide[(np.abs(wide[OWNERS_NET_INCOME_TAG] + wide[NCI_PROFIT_TAG] - total) <= SPLIT_TOLERANCE)
                & total.notna() & total.ne(0.0)]
    # A filing read from bulk and XBRL counts once (bulk first, as source_values).
    wide = wide.sort_values("source").drop_duplicates(["stock_code", "statement", "rcept_no"])
    filed, _ = _filing_days(wide)
    wide = wide.assign(_day=filed.to_numpy(), _share=(wide[NCI_PROFIT_TAG] / wide[NET_INCOME_TAG]).to_numpy())
    wide = wide[wide["_day"].notna()]
    own_day, _ = _filing_days(key)
    for i, (code, statement, day) in enumerate(zip(key["stock_code"].astype(str), key["statement"].astype(str),
                                                    own_day.to_numpy(), strict=True)):
        if pd.isna(day):
            continue
        before = wide[wide["stock_code"].eq(code) & wide["statement"].eq(statement) & (wide["_day"] < day)]
        if len(before):
            out[i] = before.sort_values(["_day", "rcept_no"])["_share"].iloc[-1]
    return out


def apply_owners_orientation(frame: pd.DataFrame, orientation: np.ndarray) -> pd.DataFrame:
    """frame (one row per filing, tag columns) with the owners and NCI net income codes read as
    _owners_code_orientation decided: swapped where ORIENT_SWAPPED, owners missing where ORIENT_UNKNOWN."""
    if OWNERS_NET_INCOME_TAG not in frame.columns:
        return frame
    frame = frame.copy()
    swap = np.asarray(orientation) == ORIENT_SWAPPED
    owners = frame[OWNERS_NET_INCOME_TAG].to_numpy(dtype="float64").copy()
    nci = frame[NCI_PROFIT_TAG].to_numpy(dtype="float64") if NCI_PROFIT_TAG in frame.columns else np.full(len(frame), np.nan)
    frame.loc[swap, OWNERS_NET_INCOME_TAG] = nci[swap]
    if NCI_PROFIT_TAG in frame.columns:
        frame.loc[swap, NCI_PROFIT_TAG] = owners[swap]
    frame.loc[np.asarray(orientation) == ORIENT_UNKNOWN, OWNERS_NET_INCOME_TAG] = np.nan
    return frame


def attach_filing_facts(
    key: pd.DataFrame,
    reference: np.ndarray,
    facts: pd.DataFrame,
    items: dict[str, str],
    *,
    flow_mask: np.ndarray,
    foreign: np.ndarray,
    split_rows: pd.DataFrame | None = None,
    prior_xbrl_rows: pd.DataFrame | None = None,
    calc_pairs: pd.DataFrame | None = None,
    value_column: str = "value",
    source: np.ndarray | None = None,
    factor: np.ndarray | None = None,
    equity_split_rows: pd.DataFrame | None = None,
    total_rows: pd.DataFrame | None = None,
    comparative_column: str | None = None,
) -> tuple[pd.DataFrame, dict[str, object], dict[str, object]]:
    """Fact values (facts column value_column) of each filing in key, one row per key row, columns = tags.

    source and factor (from an earlier call) fix the source and unit factor of each filing, so a
    comparative column (value_column="value_prior", with split_rows etc. of the same column) is
    read from the same source, scaled the same way and filled by the same owners rules.

    key: stock_code, period_end (YYYYMMDD), statement, rcept_no. reference: the filings' already
    unit-corrected values of the UNIT_CHECK_TAGS items (columns in UNIT_CHECK_TAGS order). Rules
    as in attach_annual_facts; total_rows (load_total_rows, same value column) gives the totals written
    under company codes. Returns (values, diagnostics, {"source", "factor", "flow_tags",
    "owners_orientation"}); owners_orientation (_owners_code_orientation) is for other columns of the
    same filings read without these rules (the quarterly three-month values). comparative_column: a
    filing whose bulk rows have no comparative (that column) while its XBRL rows do reads XBRL
    (source_values); pass it when a later call reads the comparative with the returned source.
    """
    key = key.reset_index(drop=True)
    owners_requested = OWNERS_NET_INCOME_TAG in items.values()
    tags = sorted(fact_tags_needed(items))
    facts = facts[facts["tag"].isin(tags)]
    stale = facts[facts["source"].eq("bulk") & facts["bulk_stale"].astype(bool)]
    bulk_keys = ["stock_code", "period_end", "statement", "rcept_no"]
    source_given = source is not None
    # comparative_column: see source_values (only when source is not given).
    values, source = source_values(key, facts, tags, value_column, source, comparative_column=comparative_column)
    # A filing with no standard-code value at all (004990 2017 Q1/H1 wrote every total and the owners
    # split under company codes) has no source; the one source of its labelled totals is used, so the
    # owners rules can check those lines. Its unit factor compares the labelled totals instead.
    source_from_label = np.zeros(len(key), dtype=bool)
    if not source_given and total_rows is not None:
        fallback = _label_source(total_rows, key)
        source_from_label = (np.asarray(source) == "") & (fallback != "")
        if source_from_label.any():
            source = np.where(source_from_label, fallback, source)
            values, source = source_values(key, facts, tags, value_column, source)

    reference = np.asarray(reference, dtype="float64")
    if factor is None:
        observed = values[list(UNIT_CHECK_TAGS.values())].to_numpy(dtype="float64").copy()
        if source_from_label.any():
            ones = np.ones(len(key))
            for column, total in (("fundamental_total_assets", "assets"), ("fundamental_total_liabilities", "liabilities"),
                                  ("fundamental_total_equity", "equity"), ("fundamental_net_income", "net_income")):
                at = list(UNIT_CHECK_TAGS).index(column)
                labelled = _label_totals(total_rows, key, source, ones, total)
                observed[source_from_label, at] = labelled[source_from_label]
        factor = unit_scale_factors(observed, reference)
    values = values.div(factor, axis=0)
    values.loc[np.asarray(foreign, dtype=bool)] = np.nan
    orientation, orientation_stats = np.full(len(values), ORIENT_AS_FILED), None
    if owners_requested:
        # DATA-049: before any rule reads them, so the NCI evidence of every rule sees the corrected codes.
        orientation, orientation_stats = _owners_code_orientation(facts, key, source, factor, values)
        swap = orientation == ORIENT_SWAPPED
        owners_filed = values[OWNERS_NET_INCOME_TAG].to_numpy(dtype="float64").copy()
        values.loc[swap, OWNERS_NET_INCOME_TAG] = values.loc[swap, NCI_PROFIT_TAG].to_numpy()
        values.loc[swap, NCI_PROFIT_TAG] = owners_filed[swap]
        values.loc[orientation == ORIENT_UNKNOWN, OWNERS_NET_INCOME_TAG] = np.nan
    equity_requested = OWNERS_EQUITY_TAG in items.values()
    if equity_requested:
        # Read before flow masking and before the owners net income rules fill anything.
        income_shows_nci = (
            values[NCI_PROFIT_TAG].fillna(0.0).ne(0.0) | values[NCI_COMPREHENSIVE_TAG].fillna(0.0).ne(0.0)
            | (values[OWNERS_NET_INCOME_TAG] - values[NET_INCOME_TAG]).abs().gt(SPLIT_TOLERANCE)
            | (values[OWNERS_NET_INCOME_TAG].notna() & values[NET_INCOME_TAG].isna())  # cannot be compared
        ).to_numpy()

    # A tag is a stock item if any bulk row has it in the balance sheet (some companies put
    # balance items in another sheet); tags never seen in a bulk file count as flow.
    bulk_sheets = facts[facts["source"].eq("bulk") & facts["sheet"].ne("")]
    stock_tags = set(bulk_sheets.loc[~bulk_sheets["sheet"].isin(FLOW_SHEETS), "tag"])
    flow_tags = [tag for tag in tags if tag not in stock_tags]
    mask = np.asarray(flow_mask, dtype=bool)
    for tag in flow_tags:
        values.loc[mask, tag] = np.nan

    filled_by_rule = np.zeros(len(values), dtype=bool)
    filled_by_split = np.zeros(len(values), dtype=bool)
    filled_by_prior = np.zeros(len(values), dtype=bool)
    filled_by_calc = np.zeros(len(values), dtype=bool)
    filled_by_line_sum = np.zeros(len(values), dtype=bool)
    blocked_by_label = np.zeros(len(values), dtype=bool)
    income_from_label = np.zeros(len(values), dtype=bool)
    if owners_requested:
        # Net income is a flow item, so it is already missing where mask or foreign applies;
        # blank it explicitly so no owners rule can fill those filings.
        net_income = values[NET_INCOME_TAG].to_numpy(dtype="float64").copy()
        blocked = mask | np.asarray(foreign, dtype=bool)
        # Without the standard code, a net income line under a company code is the total the owners
        # rules check against (it is not an output item).
        label_income = _label_totals(total_rows, key, source, factor, "net_income")
        income_from_label = np.isnan(net_income) & ~np.isnan(label_income) & ~blocked
        net_income[income_from_label] = label_income[income_from_label]
        cash_flow_differs = _cash_flow_total_rounded(total_rows, key, source) & income_from_label
        net_income[blocked] = np.nan
        split_rows = split_rows if split_rows is not None else pd.DataFrame()
        split_owners, labelled_nci, split_pairs = _owners_from_split(split_rows, key, source, factor, net_income)
        filled_by_split = values[OWNERS_NET_INCOME_TAG].isna().to_numpy() & ~np.isnan(split_owners)
        values.loc[filled_by_split, OWNERS_NET_INCOME_TAG] = split_owners[filled_by_split]
        if calc_pairs is not None:
            calc_owners = _owners_from_calc(calc_pairs, key, source, factor, net_income)
            filled_by_calc = values[OWNERS_NET_INCOME_TAG].isna().to_numpy() & ~np.isnan(calc_owners)
            values.loc[filled_by_calc, OWNERS_NET_INCOME_TAG] = calc_owners[filled_by_calc]
        if prior_xbrl_rows is not None:
            targets = (source == "xbrl") & values[OWNERS_NET_INCOME_TAG].isna().to_numpy() & ~np.isnan(net_income)
            prior_owners = _owners_from_prior_codes(split_pairs, split_rows, key, targets, prior_xbrl_rows,
                                                    factor, net_income)
            filled_by_prior = targets & ~np.isnan(prior_owners)
            values.loc[filled_by_prior, OWNERS_NET_INCOME_TAG] = prior_owners[filled_by_prior]
        owners = values[OWNERS_NET_INCOME_TAG]
        nci_absent = (
            values[NCI_PROFIT_TAG].fillna(0.0).eq(0.0) & values[NCI_EQUITY_TAG].fillna(0.0).eq(0.0)
        ).to_numpy()
        separate = key["statement"].eq("120").to_numpy()
        candidates = owners.isna().to_numpy() & ~np.isnan(net_income)
        blocked_by_label = candidates & ~separate & nci_absent & labelled_nci
        filled_by_rule = candidates & (separate | (nci_absent & ~labelled_nci))
        values.loc[filled_by_rule, OWNERS_NET_INCOME_TAG] = net_income[filled_by_rule]
        # Last, so it only fills filings every rule above left missing.
        line_sum_owners = _owners_from_line_sum(split_rows, key, source, factor, net_income)
        filled_by_line_sum = values[OWNERS_NET_INCOME_TAG].isna().to_numpy() & ~np.isnan(line_sum_owners)
        values.loc[filled_by_line_sum, OWNERS_NET_INCOME_TAG] = line_sum_owners[filled_by_line_sum]
        values.loc[orientation == ORIENT_UNKNOWN, OWNERS_NET_INCOME_TAG] = np.nan  # no rule fills these

    equity_by_split = np.zeros(len(values), dtype=bool)
    equity_rejected = np.zeros(len(values), dtype=bool)
    equity_by_rule = np.zeros(len(values), dtype=bool)
    equity_blocked = np.zeros(len(values), dtype=bool)
    equity_from_label = np.zeros(len(values), dtype=bool)
    equity_by_subtraction = np.zeros(len(values), dtype=bool)
    if equity_requested:
        # (1) an owners-labelled balance-sheet row plus a non-controlling row equal total equity;
        # (2) no sign of non-controlling interests -> total equity. Signs: the NCI equity item, a non-zero
        # non-controlling balance-sheet row, an owners-labelled balance-sheet row that differs from total
        # equity, or an income statement with non-zero NCI profit / comprehensive income or owners net
        # income different from net income.
        total_equity = values[EQUITY_TAG].to_numpy(dtype="float64").copy()
        # Total assets - total liabilities, the check on a total equity line under a company code and
        # on the subtraction below. Without the standard codes the 자산총계 / 부채총계 lines under company
        # codes are used (롯데지주 2016-2017, 한샘, 롯데렌탈 wrote them only so); they only enter this check.
        assets = values[ASSETS_TAG].to_numpy(dtype="float64").copy()
        liabilities = values[LIABILITIES_TAG].to_numpy(dtype="float64").copy()
        # Label totals are read from total_rows, not values, so the foreign-currency rows are removed
        # here as they were from values (DATA-029; 두산밥캣 reports in USD from 2024 Q2).
        is_foreign = np.asarray(foreign, dtype=bool)
        label_assets = _label_totals(total_rows, key, source, factor, "assets")
        label_liabilities = _label_totals(total_rows, key, source, factor, "liabilities")
        label_assets[is_foreign] = np.nan
        label_liabilities[is_foreign] = np.nan
        assets_from_label = np.isnan(assets) & ~np.isnan(label_assets)
        liabilities_from_label = np.isnan(liabilities) & ~np.isnan(label_liabilities)
        assets[assets_from_label] = label_assets[assets_from_label]
        liabilities[liabilities_from_label] = label_liabilities[liabilities_from_label]
        balances = np.abs(assets - liabilities - total_equity) <= SPLIT_TOLERANCE
        label_equity = _label_totals(total_rows, key, source, factor, "equity")
        label_equity[is_foreign] = np.nan
        equity_from_label = (np.isnan(total_equity) & ~np.isnan(label_equity)
                             & (np.abs(assets - liabilities - label_equity) <= SPLIT_TOLERANCE))
        total_equity[equity_from_label] = label_equity[equity_from_label]
        balances |= equity_from_label
        rows = equity_split_rows if equity_split_rows is not None else pd.DataFrame()
        # DATA-033: a filed owners value is dropped when it fails owners (+ NCI) = total equity and
        # the tag's own label is not the owners' share (companies put the tag on capital stock etc.).
        # Without total equity nothing can be checked, so the label alone decides. The NCI item only
        # counts when its own label does not name another item (004740 put it on 연결결손금).
        filed = values[OWNERS_EQUITY_TAG].to_numpy(dtype="float64")
        nci_equity = values[NCI_EQUITY_TAG].to_numpy(dtype="float64")
        nci_elsewhere = _tag_label_on_own_source(facts, key, source, NCI_EQUITY_TAG, _is_other_than_nci_label)
        identity = (np.abs(filed - total_equity) <= SPLIT_TOLERANCE) | (
            (np.abs(filed + nci_equity - total_equity) <= SPLIT_TOLERANCE) & ~nci_elsewhere)
        _, nci_rows = _split_candidates(rows, key, source, factor)
        # The NCI item's own row is a split row by its tag; on another item it does not count here either.
        nci_rows = nci_rows[~(nci_rows["tag"].eq(NCI_EQUITY_TAG).to_numpy()
                              & nci_elsewhere[nci_rows["_pos"].to_numpy(dtype="int64")])]
        pos = nci_rows["_pos"].to_numpy(dtype="int64")
        row_fits = np.abs(filed[pos] + nci_rows["value"].to_numpy(dtype="float64") - total_equity[pos]) <= SPLIT_TOLERANCE
        identity[pos[row_fits]] = True
        equity_rejected = ~np.isnan(filed) & ~identity & ~_tag_has_owner_label(facts, key, source, OWNERS_EQUITY_TAG)
        values.loc[equity_rejected, OWNERS_EQUITY_TAG] = np.nan
        split_equity, labelled_nci_equity, _ = _owners_from_split(rows, key, source, factor, total_equity)
        equity_by_split = values[OWNERS_EQUITY_TAG].isna().to_numpy() & ~np.isnan(split_equity)
        values.loc[equity_by_split, OWNERS_EQUITY_TAG] = split_equity[equity_by_split]
        owner_rows, _ = _split_candidates(rows, key, source, factor)
        owner_rows = owner_rows[np.abs(owner_rows["value"].to_numpy(dtype="float64")
                                       - total_equity[owner_rows["_pos"].to_numpy(dtype="int64")]) > SPLIT_TOLERANCE]
        owner_differs = np.zeros(len(values), dtype=bool)
        owner_differs[owner_rows["_pos"].to_numpy(dtype="int64")] = True
        no_nci_equity = values[NCI_EQUITY_TAG].fillna(0.0).eq(0.0).to_numpy()
        separate = key["statement"].eq("120").to_numpy()
        candidates = values[OWNERS_EQUITY_TAG].isna().to_numpy() & ~np.isnan(total_equity)
        other_signs = labelled_nci_equity | owner_differs | income_shows_nci
        equity_blocked = candidates & ~separate & no_nci_equity & other_signs
        equity_by_rule = candidates & (separate | (no_nci_equity & ~other_signs))
        values.loc[equity_by_rule, OWNERS_EQUITY_TAG] = total_equity[equity_by_rule]
        # Last: owners = total equity - NCI (IAS 1 presents equity as exactly these two), with total
        # equity = assets - liabilities and one non-controlling value (filed owners values that failed
        # the identities above were dropped, so their filings are filled here too).
        nci_value = _subtraction_nci(rows, key, source, factor, nci_equity, nci_elsewhere)
        # NCI 0 makes the subtraction total equity, which rule 2 refuses when other NCI signs exist.
        equity_by_subtraction = (values[OWNERS_EQUITY_TAG].isna().to_numpy() & ~np.isnan(total_equity)
                                 & balances & ~np.isnan(nci_value) & ~separate & ~((nci_value == 0.0) & other_signs))
        values.loc[equity_by_subtraction, OWNERS_EQUITY_TAG] = (total_equity - nci_value)[equity_by_subtraction]

    stale_keys = set(map(tuple, stale[bulk_keys].drop_duplicates().to_numpy()))
    stale_events = int(sum(tuple(row) in stale_keys for row in key[bulk_keys].to_numpy()))
    diagnostics: dict[str, object] = {
        "events": len(key),
        "events_by_source": {name or "none": int((source == name).sum()) for name in ("bulk", "xbrl", "")},
        "events_source_from_label_totals": int(source_from_label.sum()),
        "events_source_from_label_totals_examples": key.loc[source_from_label, ["stock_code", "period_end", "rcept_no"]]
        .head(20).to_dict("records"),
        "events_with_stale_bulk_only": stale_events,
        "unit_scaled_events": int((factor != 1.0).sum()),
        "unit_scaled_examples": key.loc[factor != 1.0, ["stock_code", "period_end", "rcept_no"]]
        .assign(factor=factor[factor != 1.0]).head(20).to_dict("records"),
        "foreign_events": int(np.asarray(foreign, dtype=bool).sum()),
        "flow_masked_events": int(mask.sum()),
        "flow_tags": [tag for tag in items.values() if tag in flow_tags],
        "items": {
            name: {"tag": tag, "events_with_value": int(values[tag].notna().sum())}
            for name, tag in items.items()
        },
    }
    if owners_requested:
        diagnostics["owners_net_income_filled_split"] = int(filled_by_split.sum())
        diagnostics["owners_net_income_filled_calc"] = int(filled_by_calc.sum())
        diagnostics["owners_net_income_filled_prior_code"] = int(filled_by_prior.sum())
        diagnostics["owners_net_income_filled_no_nci"] = int(filled_by_rule.sum())
        diagnostics["owners_net_income_no_nci_blocked_by_label"] = int(blocked_by_label.sum())
        diagnostics["owners_net_income_filled_line_sum"] = int(filled_by_line_sum.sum())
        diagnostics["owners_net_income_filled_line_sum_examples"] = (
            key.loc[filled_by_line_sum, ["stock_code", "period_end", "statement", "rcept_no"]].head(20).to_dict("records"))
        diagnostics["owners_net_income_total_from_label"] = int(income_from_label.sum())
        diagnostics["owners_net_income_total_cash_flow_differs"] = int(cash_flow_differs.sum())
        diagnostics["owners_net_income_total_cash_flow_differs_examples"] = (
            key.loc[cash_flow_differs, ["stock_code", "period_end", "statement", "rcept_no"]].head(20).to_dict("records"))
        diagnostics["owners_net_income_code_orientation"] = orientation_stats
    if equity_requested:
        diagnostics["owners_equity_filed_rejected"] = int(equity_rejected.sum())
        diagnostics["owners_equity_filed_rejected_examples"] = (
            key.loc[equity_rejected, ["stock_code", "period_end", "statement", "rcept_no"]].head(20).to_dict("records"))
        diagnostics["owners_equity_filled_split"] = int(equity_by_split.sum())
        diagnostics["owners_equity_filled_no_nci"] = int(equity_by_rule.sum())
        diagnostics["owners_equity_no_nci_blocked"] = int(equity_blocked.sum())
        diagnostics["owners_equity_total_from_label"] = int(equity_from_label.sum())
        balance_from_label = (assets_from_label | liabilities_from_label) & (equity_from_label | equity_by_subtraction)
        diagnostics["owners_equity_balance_from_label"] = int(balance_from_label.sum())
        diagnostics["owners_equity_balance_from_label_examples"] = (
            key.loc[balance_from_label, ["stock_code", "period_end", "statement", "rcept_no"]].head(20).to_dict("records"))
        diagnostics["owners_equity_filled_subtraction"] = int(equity_by_subtraction.sum())
        diagnostics["owners_equity_filled_subtraction_examples"] = (
            key.loc[equity_by_subtraction, ["stock_code", "period_end", "statement", "rcept_no"]].head(20).to_dict("records"))
    return values, diagnostics, {"source": source, "factor": factor, "flow_tags": flow_tags,
                                 "owners_orientation": orientation}



def attach_annual_facts(
    events: pd.DataFrame,
    facts: pd.DataFrame,
    items: dict[str, str],
    *,
    flow_mask: np.ndarray,
    foreign: np.ndarray,
    split_rows: pd.DataFrame | None = None,
    prior_xbrl_rows: pd.DataFrame | None = None,
    calc_pairs: pd.DataFrame | None = None,
    equity_split_rows: pd.DataFrame | None = None,
    filing_versions: pd.DataFrame | None = None,
    total_rows: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, object]]:
    """Fact item values for each annual filing event (one row per events row, same index).

    events: annual events with stock_code, basDt, fnclDcd (the statement the cache uses),
    rcept_no and the UNIT_CHECK_TAGS columns. A filing takes its values from one source:
    the bulk row of the same company, period, statement and filing number (bulk rows belong
    to the final filing; rows marked bulk_stale are not used), else the XBRL facts of the
    same filing number and statement. Then:
    - unit errors: the filing's UNIT_CHECK_TAGS values are compared with the events' values
      (dart_xbrl.unit_scale_factors); a filing 1,000x or 1,000,000x too large has every item
      divided by that factor. Only the filing itself is compared, so nothing later is used.
    - foreign: amounts of foreign-currency filings are missing (DATA-029).
    - flow_mask: flow items (tags with no balance-sheet row in the bulk files, including tags
      never seen there)
      are missing where the period is not one full fiscal year (DATA-024, DATA-025).
    - owners net income (OWNERS_NET_INCOME_TAG), when missing:
      1. split_rows (load_annual_split_rows) of the filing's own source (bulk labels, or XBRL
         labels from the stored linkbases): an owners-labelled value that with a
         non-controlling-labelled value adds up to net income, if exactly one such value exists
         (_owners_from_split).
      2. calc_pairs (load_annual_calc_pairs): the filing's own calculation linkbase breaks net
         income into an owners item and a non-controlling item that add up (_owners_from_calc).
      3. prior_xbrl_rows (load_annual_xbrl_rows of the split_rows tags) of an XBRL-sourced
         filing: the code pairs step 1 matched in earlier filings of the same company,
         identity-checked again in this filing (_owners_from_prior_codes).
      4. else a filing with no non-controlling interests (separate statement used, or no NCI
         profit and NCI equity item or both zero, and no non-zero row labelled non-controlling)
         takes its net income (NET_INCOME_TAG).
      5. else the sum of the filing's owners lines (codes named like the owners code, or owners labels)
         when it plus or minus the one non-controlling value equals net income (_owners_from_line_sum).
      Without NET_INCOME_TAG, steps 1-5 use the one distinct net income line of total_rows
      (load_total_rows: a 당기/분기/반기순이익 label in IS, CIS or CF). Net income - NCI profit is not
      used (see _subtraction_nci).
    - owners / NCI net income codes holding each other's value (DATA-049) are read the other way round,
      or left missing when the evidence filed by then does not decide (_owners_code_orientation).
    - owners equity (OWNERS_EQUITY_TAG): a filed value that fails owners = total equity, owners +
      NCI equity item = total equity and owners + a non-controlling balance-sheet row = total equity
      (1 won), and whose tag has no owners label in the filing's source (DATA-033), counts as missing.
      Without total equity the identities fail, so the label decides; the NCI item (and its own
      split row) counts only when its label is empty or non-controlling (비지배, 소수주주, 외부주주).
      When missing: 1. equity_split_rows (load_annual_split_rows
      with sheets=EQUITY_SPLIT_SHEETS) of the filing's own source: an owners-labelled balance-sheet
      value that with a non-controlling value adds up to total equity (EQUITY_TAG), if exactly one
      such value exists; 2. else a filing with no sign of non-controlling interests takes total equity:
      separate statement, or the NCI equity item missing or zero, no non-zero non-controlling
      balance-sheet row, no owners-labelled balance-sheet row different from total equity, NCI profit
      and NCI comprehensive income missing or zero, and owners net income missing or equal to net
      income (present owners net income with missing net income blocks; EQUITY_NCI_EVIDENCE_TAGS,
      read before flow masking); 3. else owners = total equity - NCI, when the consolidated filing has
      total assets - total liabilities = total equity (1 won) and one distinct non-controlling value
      (_subtraction_nci: the NCI equity item under the label rule above, or balance-sheet rows labelled
      non-controlling; no liability line such as 비지배지분부채). An NCI value of 0 with other signs of
      non-controlling interests (rule 2) fills nothing. Without EQUITY_TAG, a 자본총계 line of total_rows equal
      to assets - liabilities is total equity for these rules; without the standard assets / liabilities
      codes, their 자산총계 / 부채총계 lines of total_rows enter that check (not foreign-currency filings).
    Non-controlling labels include the older names 소수주주 and 외부주주 (NCI_LABEL_WORDS).
    Zero stays zero; no other fallback is applied.
    - filing_versions (dart_xbrl.annual_filing_versions): an attachment filing ([첨부정정], [첨부추가])
      without fact rows reads an earlier version's facts when the totals match
      (attachment_fact_receipts, DATA-047).
    """
    events = events.reset_index(names="_event_index")
    key = pd.DataFrame(
        {
            "stock_code": events["stock_code"].astype(str).to_numpy(),
            "period_end": events["basDt"].astype(str).str.replace(r"\D", "", regex=True).to_numpy(),
            "statement": events["fnclDcd"].astype(str).to_numpy(),
            "rcept_no": events["rcept_no"].fillna("").astype(str).to_numpy(),
        }
    )
    reference = events[list(UNIT_CHECK_TAGS)].to_numpy(dtype="float64")
    attachment_stats = None
    if filing_versions is not None:
        receipts, attachment_stats = attachment_fact_receipts(key, reference, facts, filing_versions)
        key["rcept_no"] = receipts
    values, diagnostics, _ = attach_filing_facts(
        key,
        reference,
        facts,
        items,
        flow_mask=flow_mask,
        foreign=foreign,
        split_rows=split_rows,
        prior_xbrl_rows=prior_xbrl_rows,
        calc_pairs=calc_pairs,
        equity_split_rows=equity_split_rows,
        total_rows=total_rows,
    )
    out = pd.DataFrame(
        {f"{FACT_COLUMN_PREFIX}{name}": values[tag].to_numpy() for name, tag in items.items()},
        index=events["_event_index"].to_numpy(),
    )
    if attachment_stats is not None:
        diagnostics["attachment_filings"] = attachment_stats
    return out, diagnostics


def main() -> int:
    args = parse_args()
    sources = {item.strip() for item in args.sources.split(",") if item.strip()}
    unknown = sources - {"bulk", "xbrl"}
    if unknown:
        raise SystemExit(f"Unknown sources: {sorted(unknown)}")
    years = {int(item) for item in args.years.split(",") if item.strip()} or None
    out_dir = Path(args.out_dir)
    disclosures = pd.read_parquet(DISCLOSURES_FILE)
    corp_map = pd.read_parquet(CORP_MAP_FILE)
    versions = filing_versions(disclosures)
    report: dict[str, object] = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "years": sorted(years) if years else "all",
    }
    if "bulk" in sources:
        report["bulk"] = build_bulk(Path(args.bulk_dir), out_dir, versions, corp_map, years)
        print("bulk:", json.dumps(report["bulk"], ensure_ascii=False))
    if "xbrl" in sources:
        report["xbrl"] = build_xbrl(Path(args.xbrl_dir), out_dir, versions, corp_map, years,
                                    Path(args.linkbase_dir))
        print("xbrl:", json.dumps(report["xbrl"], ensure_ascii=False))
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "facts_report.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    previous.update(report)
    path.write_text(json.dumps(previous, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
