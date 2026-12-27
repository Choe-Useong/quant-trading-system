#!/usr/bin/env python3
from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from io import BytesIO
from pathlib import Path
from threading import Event, Lock
from zipfile import ZipFile

import gzip
import sys

import pandas as pd


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.storage import replace_file
from scripts.kr_stocks.dart_share_counts import (  # noqa: E402
    DOCUMENT_STATUS_COLUMNS,
    DOCUMENT_STATUS_FILE,
    DOCUMENT_URL,
    SHARE_COUNT_FILE,
    SHARE_COUNT_STATUS_FILE,
    SHARE_COUNT_URL,
    STATUS_COLUMNS as SHARE_COUNT_STATUS_COLUMNS,
    document_share_rows,
    document_targets,
    normalize_share_rows,
    requests_to_make,
    share_count_targets,
)
from scripts.kr_stocks.dart_xbrl import (  # noqa: E402
    ANNUAL_DURATION_DAYS,
    ANNUAL_REPORT_CODE,
    FLOW_ITEM_COLUMNS,
    INSTANT_ITEMS,
    PERIODIC_REPORT_CODES,
    Q1_REPORT_CODE,
    QUARTER_DURATION_DAYS,
    XBRL_ITEM_COLUMNS,
    YTD_DURATION_DAYS,
    annual_filing_versions,
    instance_from_zip,
    linkbases_from_zip,
    multi_period_year_periods,
    parse_annual_instance,
    parse_instance,
    quarter_filing_versions,
)

DEFAULT_RAW_DIR = ROOT / "data" / "kr_stocks" / "raw"
# Candidate codes come from the KRX price file, which keeps delisted codes (DATA-019).
DEFAULT_CLOSE_FILE = DEFAULT_RAW_DIR / "close_krx_adj.parquet"

DART_CORP_CODE_URL = "https://opendart.fss.or.kr/api/corpCode.xml"
DART_COMPANY_URL = "https://opendart.fss.or.kr/api/company.json"
DART_LIST_URL = "https://opendart.fss.or.kr/api/list.json"
DART_XBRL_URL = "https://opendart.fss.or.kr/api/fnlttXbrl.xml"
DART_MULTI_ACCOUNT_URL = "https://opendart.fss.or.kr/api/fnlttMultiAcnt.json"
DATA_GO_SUMMARY_URL = (
    "https://apis.data.go.kr/1160100/service/"
    "GetFinaStatInfoService_V2/getSummFinaStat_V2"
)
DATA_GO_COMPANY_PROFILE_URL = (
    "https://apis.data.go.kr/1160100/service/"
    "GetCorpBasicInfoService_V2/getCorpOutline_V2"
)
DATA_GO_STOCK_ISSUANCE_URL = (
    "https://apis.data.go.kr/1160100/"
    "GetStkIssuInfoService/getStkIssuInfo"
)
DATA_GO_STOCK_DIVIDEND_URL = (
    "https://apis.data.go.kr/1160100/"
    "GetStocDiviInfoService_V2/getDiviInfo_V2"
)

CORP_MAP_FILE = "fundamental_corp_map.parquet"
DART_CORP_CODES_FILE = "fundamental_dart_corp_codes.parquet"
DISCLOSURE_FILE = "fundamental_disclosures.parquet"
SUMMARY_FILE = "fundamental_summary.parquet"
COMPANY_PROFILE_FILE = "fundamental_company_profiles.parquet"
INDUSTRY_MAP_FILE = "fundamental_industry_map.parquet"
STOCK_ISSUANCE_FILE = "fundamental_stock_issuance_disclosures.parquet"
STOCK_DIVIDEND_FILE = "fundamental_stock_dividends.parquet"
XBRL_VALUES_FILE = "fundamental_xbrl_values.parquet"
XBRL_INSTANCE_DIR = "fundamental_xbrl_instances"
# Label, calculation and presentation linkbases of each stored instance: one small zip
# per filing (<rcept_no>.zip; an empty zip when the filing had none).
XBRL_LINKBASE_DIR = "fundamental_xbrl_linkbases"
REPORT_FILE = "fundamental_download_report.json"
# A company without a periodic filing for this long before the newest one is treated as no longer filing.
DISCLOSURE_INACTIVE_DAYS = 400
# Report key: when each source was last downloaded ({source: ISO time}). The cache build
# checks these so the disclosure list and the latest-value sources come from the same time
# (DATA-028); live updates read the disclosure time to decide when a refresh is due.
SOURCE_REFRESH_KEY = "source_refreshed_at"
QUARTERLY_VALUES_FILE = "fundamental_quarterly_values.parquet"

# The filing's comparative column (previous fiscal year, one year before basDt):
# balance-sheet items at that date and flow items for that year (DATA-027).
XBRL_PRIOR_COLUMNS = tuple(f"{column}_prior" for column in XBRL_ITEM_COLUMNS)
XBRL_NUMBER_COLUMNS = (*XBRL_ITEM_COLUMNS, *XBRL_PRIOR_COLUMNS)
XBRL_VALUE_COLUMNS = [
    "rcept_no",
    "corp_code",
    "period_ym",
    "basDt",
    "statement",
    *XBRL_ITEM_COLUMNS,
    "tags",
    "status",
    "fetched_at",
    "prior_end",
    *XBRL_PRIOR_COLUMNS,
]
# Quarterly values: one row per filing (rcept_no) and statement (110 consolidated,
# 120 separate). Flow items have the quarter's three months (_3m; empty for annual
# reports) and the fiscal year to date (_ytd; the full year for annual reports);
# balance-sheet items are the period-end values.
# The filing's own comparative figures are kept with a _prior suffix: balance-sheet
# items at the previous fiscal year end (prior_balance_date) and flow items for the
# same period one year earlier (prior_period_end). They are what the filing itself
# printed, so a unit error in the filing shows up in them too (DATA-027).
QUARTERLY_FLOW_COLUMNS = tuple(
    f"{column}{suffix}" for column in FLOW_ITEM_COLUMNS for suffix in ("_3m", "_ytd")
)
QUARTERLY_INSTANT_COLUMNS = tuple(column for column in XBRL_ITEM_COLUMNS if column in INSTANT_ITEMS)
QUARTERLY_PRIOR_FLOW_COLUMNS = tuple(
    f"{column}_prior{suffix}" for column in FLOW_ITEM_COLUMNS for suffix in ("_3m", "_ytd")
)
QUARTERLY_PRIOR_INSTANT_COLUMNS = tuple(f"{column}_prior" for column in QUARTERLY_INSTANT_COLUMNS)
QUARTERLY_NUMBER_COLUMNS = (
    *QUARTERLY_FLOW_COLUMNS,
    *QUARTERLY_INSTANT_COLUMNS,
    *QUARTERLY_PRIOR_FLOW_COLUMNS,
    *QUARTERLY_PRIOR_INSTANT_COLUMNS,
)
QUARTERLY_VALUE_COLUMNS = [
    "rcept_no",
    "corp_code",
    "stock_code",
    "bsns_year",
    "reprt_code",
    "statement",
    "period_start",
    "period_end",
    "prior_balance_date",
    "prior_period_end",
    "currency",
    *QUARTERLY_NUMBER_COLUMNS,
    "source",
    "status",
    "fetched_at",
]
# fnlttMultiAcnt responses as received, one file per business year and report code,
# so the values file can be rebuilt without API calls (--reparse-xbrl).
QUARTERLY_MULTI_RAW_DIR = "fundamental_quarterly_multi_raw"
MULTI_RAW_COLUMNS = [
    "rcept_no", "reprt_code", "bsns_year", "corp_code", "stock_code", "fs_div", "fs_nm",
    "sj_div", "sj_nm", "account_nm", "thstrm_nm", "thstrm_dt", "thstrm_amount",
    "thstrm_add_amount", "frmtrm_nm", "frmtrm_dt", "frmtrm_amount", "frmtrm_add_amount",
    "bfefrmtrm_nm", "bfefrmtrm_dt", "bfefrmtrm_amount", "ord", "currency", "fetched_at",
]
QUARTERLY_START_YEAR = 2016  # fnlttMultiAcnt has no data before business year 2016
MULTI_ACCOUNT_BATCH = 100  # corp_codes per fnlttMultiAcnt call (101 -> status 021)
# fnlttMultiAcnt account_nm -> output item. 당기순이익(손실) appears twice per
# statement with the same value; the first (lowest ord) is used.
MULTI_ACCOUNT_ITEMS = {
    "매출액": "fundamental_revenue",
    "영업이익": "fundamental_operating_profit",
    "법인세차감전 순이익": "fundamental_pretax_income",
    "당기순이익(손실)": "fundamental_net_income",
    "자산총계": "fundamental_total_assets",
    "부채총계": "fundamental_total_liabilities",
    "자본총계": "fundamental_total_equity",
}
STATEMENT_BY_FS_DIV = {"CFS": "110", "OFS": "120"}

# Summary items whose absence on a final filing is worth an XBRL lookup.
XBRL_FILL_SUMMARY_COLUMNS = {
    "enpBzopPft",
    "enpCrtmNpf",
    "iclsPalClcAmt",
    "enpTastAmt",
    "enpTdbtAmt",
    "enpTcptAmt",
}

DISCLOSURE_COLUMNS = [
    "corp_cls",
    "corp_name",
    "corp_code",
    "stock_code",
    "report_nm",
    "rcept_no",
    "flr_nm",
    "rcept_dt",
    "rm",
]

SUMMARY_COLUMNS = [
    "basDt",
    "bizYear",
    "crno",
    "curCd",
    "fnclDcd",
    "fnclDcdNm",
    "enpSaleAmt",
    "enpBzopPft",
    "enpCrtmNpf",
    "iclsPalClcAmt",
    "enpTastAmt",
    "enpTdbtAmt",
    "enpTcptAmt",
    "enpCptlAmt",
    "fnclDebtRto",
]

COMPANY_PROFILE_SOURCE_COLUMNS = [
    "actnAudpnNm",
    "audtRptOpnnCtt",
    "bzno",
    "corpDcd",
    "corpDcdNm",
    "corpEnsnNm",
    "corpNm",
    "corpRegMrktDcd",
    "corpRegMrktDcdNm",
    "crno",
    "empeAvgCnwkTermCtt",
    "enpBsadr",
    "enpDtadr",
    "enpEmpeCnt",
    "enpEstbDt",
    "enpFxno",
    "enpHmpgUrl",
    "enpKosdaqLstgAbolDt",
    "enpKosdaqLstgDt",
    "enpKrxLstgAbolDt",
    "enpKrxLstgDt",
    "enpMainBizNm",
    "enpMntrBnkNm",
    "enpOzpno",
    "enpPbanCmpyNm",
    "enpPn1AvgSlryAmt",
    "enpRprFnm",
    "enpStacMm",
    "enpTlno",
    "enpXchgLstgAbolDt",
    "enpXchgLstgDt",
    "fssCorpChgDtm",
    "fssCorpUnqNo",
    "fstOpegDt",
    "lastOpegDt",
    "sicNm",
    "smenpYn",
]

COMPANY_PROFILE_COLUMNS = [
    "stock_code",
    "corp_code",
    "query_bas_dt",
    "fetched_at",
    *COMPANY_PROFILE_SOURCE_COLUMNS,
]

INDUSTRY_MAP_COLUMNS = [
    "stock_code",
    "corp_code",
    "crno",
    "corp_name",
    "listed_name",
    "industry_name",
    "industry_first_observed_date",
    "industry_last_observed_date",
    "main_business_name",
    "main_business_first_observed_date",
    "main_business_last_observed_date",
    "market_name",
    "employee_count",
    "establishment_date",
    "source_query_date",
    "fetched_at",
]

STOCK_ISSUANCE_COLUMNS = [
    "basDt",
    "bizYear",
    "corpPtrnSeNm",
    "corpSeNo",
    "corpNm",
    "crno",
    "rcptNo",
    "dataSno",
    "stckIssuTcntClsfNm",
    "issuSchStckTcnt",
    "acmlIssuStckTcnt",
    "acmlDcrsStckTcnt",
    "rdcpTcnt",
    "pftIcnrTcnt",
    "rdptStckRdptTcnt",
    "etcStckTcnt",
    "maxIssuStckTcnt",
    "trsstcCnt",
    "otsstcCnt",
    "stckItmsCd",
    "stacDt",
]

STOCK_ISSUANCE_KEY_COLUMNS = ["corpSeNo", "bizYear", "rcptNo", "dataSno"]

STOCK_DIVIDEND_COLUMNS = [
    "basDt",
    "crno",
    "isinCd",
    "stckIssuCmpyNm",
    "isinCdNm",
    "scrsItmsKcd",
    "scrsItmsKcdNm",
    "stckParPrc",
    "trsnmDptyDcd",
    "trsnmDptyDcdNm",
    "stckStacMd",
    "dvdnBasDt",
    "cashDvdnPayDt",
    "stckHndvDt",
    "stckDvdnRcd",
    "stckDvdnRcdNm",
    "stckGenrDvdnAmt",
    "stckGrdnDvdnAmt",
    "stckGenrCashDvdnRt",
    "stckGenrDvdnRt",
    "cashGrdnDvdnRt",
    "stckGrdnDvdnRt",
]

STOCK_DIVIDEND_KEY_COLUMNS = [
    "isinCd",
    "dvdnBasDt",
    "cashDvdnPayDt",
    "stckDvdnRcd",
]
STOCK_DIVIDEND_REQUIRED_KEY_COLUMNS = [
    "isinCd",
    "dvdnBasDt",
    "stckDvdnRcd",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Download point-in-time inputs for Korean-stock fundamentals. "
            "OpenDART supplies company mappings and filing dates; data.go.kr supplies summary values."
        )
    )
    parser.add_argument("--raw-dir", default=str(DEFAULT_RAW_DIR))
    parser.add_argument("--close-file", default=str(DEFAULT_CLOSE_FILE))
    parser.add_argument("--start-year", type=int, default=2015)
    parser.add_argument("--end-year", type=int, default=0)
    parser.add_argument("--end-date", default="")
    parser.add_argument(
        "--codes",
        default="",
        help="Optional comma-separated six-character stock-code allow-list.",
    )
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--timeout-seconds", type=float, default=60.0)
    parser.add_argument("--request-retries", type=int, default=5)
    parser.add_argument("--request-sleep-seconds", type=float, default=0.05)
    parser.add_argument(
        "--dart-max-requests-per-minute",
        "--max-requests-per-minute",
        dest="dart_max_requests_per_minute",
        type=float,
        default=480.0,
        help="OpenDART request-start limit shared by all worker threads.",
    )
    parser.add_argument("--dart-max-requests-per-run", type=int, default=9000)
    parser.add_argument("--data-go-max-requests-per-minute", type=float, default=60.0)
    parser.add_argument("--data-go-max-requests-per-run", type=int, default=9000)
    parser.add_argument(
        "--checkpoint-every",
        type=int,
        default=100,
        help="Save completed company mappings after this many new requests.",
    )
    parser.add_argument(
        "--corp-code-cache-max-age-days",
        type=float,
        default=7.0,
        help="Reuse the cached OpenDART company-code list for this many days.",
    )
    parser.add_argument("--refresh-corp-codes", action="store_true")
    parser.add_argument("--disclosure-overlap-days", type=int, default=120)
    parser.add_argument(
        "--small-universe-threshold",
        type=int,
        default=100,
        help="Use per-company financial requests at or below this many mapped companies.",
    )
    parser.add_argument("--skip-disclosures", action="store_true")
    parser.add_argument("--skip-financials", action="store_true")
    parser.add_argument(
        "--include-company-profiles",
        action="store_true",
        help=(
            "Download company-profile history and build a latest non-empty industry map. "
            "Existing companies are reused unless --refresh-company-profiles is set."
        ),
    )
    parser.add_argument(
        "--refresh-company-profiles",
        action="store_true",
        help="Refetch company profiles already present in the raw cache.",
    )
    parser.add_argument(
        "--include-stock-issuance",
        action="store_true",
        help=(
            "Download Financial Services Commission stock-issuance disclosures "
            "in addition to the existing fundamental inputs."
        ),
    )
    parser.add_argument(
        "--stock-issuance-only",
        action="store_true",
        help=(
            "Download and validate only stock-issuance disclosures without "
            "calling OpenDART or rebuilding the other fundamental inputs."
        ),
    )
    parser.add_argument("--stock-issuance-start-year", type=int, default=2015)
    parser.add_argument(
        "--stock-issuance-end-year",
        type=int,
        default=0,
        help="Last stock-issuance business year; 0 means the current year.",
    )
    parser.add_argument(
        "--include-dividends",
        action="store_true",
        help=(
            "Download Financial Services Commission stock-dividend history "
            "in addition to the existing fundamental inputs."
        ),
    )
    parser.add_argument(
        "--dividends-only",
        action="store_true",
        help=(
            "Download and validate only stock-dividend history without "
            "calling OpenDART or rebuilding the other fundamental inputs."
        ),
    )
    parser.add_argument(
        "--include-xbrl-versions",
        action="store_true",
        help=(
            "After the summary update, download annual-report XBRL for earlier "
            "filing versions of corrected periods and for final filings with "
            "missing summary items (used by the cache build --use-xbrl-versions)."
        ),
    )
    parser.add_argument(
        "--xbrl-versions-only",
        action="store_true",
        help=(
            "Download only the annual-report XBRL targets from the existing raw "
            "corp map, disclosures and summary."
        ),
    )
    parser.add_argument(
        "--company-industry-only",
        action="store_true",
        help=(
            "Fill empty induty_code (KSIC) values in the existing corp map from the "
            "OpenDART company profile; nothing else is updated."
        ),
    )
    parser.add_argument(
        "--xbrl-max-requests-per-run",
        type=int,
        default=8000,
        help="OpenDART request cap for XBRL downloads in one run.",
    )
    parser.add_argument(
        "--reparse-xbrl",
        action="store_true",
        help="Re-parse stored XBRL instances (no API calls) before downloading.",
    )
    parser.add_argument(
        "--xbrl-linkbases-only",
        action="store_true",
        help=(
            "Download only the label, calculation and presentation linkbases of stored XBRL "
            "instances that have none yet (new XBRL downloads store them already)."
        ),
    )
    parser.add_argument(
        "--include-quarterly",
        action="store_true",
        help=(
            "After the disclosure update, download quarterly, half-year and annual report "
            "values (fnlttMultiAcnt, 2016+) and the XBRL of their other filing versions "
            "into fundamental_quarterly_values.parquet. Annual files are not changed."
        ),
    )
    parser.add_argument(
        "--quarterly-only",
        action="store_true",
        help="Download only the quarterly values from the existing raw corp map and disclosures.",
    )
    parser.add_argument(
        "--share-counts-only",
        action="store_true",
        help="Download only DART share counts (stockTotqySttus) of periodic reports, from the existing "
        "raw quarterly values and disclosures. Resumable; stops at --share-count-max-requests.",
    )
    parser.add_argument(
        "--share-count-max-requests",
        type=int,
        default=3000,
        help="DART share-count requests per run. The key is shared with the daily raw update (about "
        "20,000 requests a day in all), so keep a margin.",
    )
    parser.add_argument(
        "--share-count-documents-only",
        action="store_true",
        help="Read the share-count table of report bodies (document.xml) for filings the structured "
        "DART table does not cover (corrected later, or empty). Needs --share-counts-only rows first.",
    )
    parser.add_argument("--share-count-document-max-requests", type=int, default=300,
                        help="Report-body downloads per run (each is a few MB).")
    parser.add_argument(
        "--share-count-priority-codes",
        default="",
        help="Comma-separated stock codes, or a text file with one per line, requested first.",
    )
    parser.add_argument("--quarterly-start-year", type=int, default=QUARTERLY_START_YEAR)
    parser.add_argument(
        "--quarterly-end-year",
        type=int,
        default=0,
        help="Last business year of quarterly values; 0 means the current year.",
    )
    parser.add_argument(
        "--quarterly-refresh-years",
        type=int,
        default=2,
        help=(
            "Request the last N business years again for every company (late filings and "
            "corrections); older years already stored are requested only for new companies."
        ),
    )
    return parser.parse_args()


def _resolve(path: str | Path) -> Path:
    path = Path(path)
    return path if path.is_absolute() else ROOT / path


def _normalize_code(value: object) -> str:
    return str(value or "").strip().upper().zfill(6)


def _load_env() -> None:
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _required_env(name: str) -> str:
    value = str(os.environ.get(name, "")).strip()
    if not value:
        raise ValueError(f"{name} is missing from the environment or .env")
    return value


class HttpClient:
    def __init__(
        self,
        *,
        timeout: float,
        retries: int,
        sleep_seconds: float,
        max_requests_per_minute: float = 480.0,
        max_requests: int | None = None,
        service_name: str = "API",
    ) -> None:
        self.timeout = max(float(timeout), 1.0)
        self.retries = max(int(retries), 1)
        self.sleep_seconds = max(float(sleep_seconds), 0.0)
        requests_per_minute = max(float(max_requests_per_minute), 1.0)
        self._request_interval_seconds = 60.0 / requests_per_minute
        self._rate_lock = Lock()
        self._next_request_at = 0.0
        self._request_count_lock = Lock()
        self._request_count = 0
        self._max_requests = None if max_requests is None else max(int(max_requests), 1)
        self.service_name = str(service_name)

    @property
    def request_count(self) -> int:
        with self._request_count_lock:
            return self._request_count

    def _reserve_request(self) -> None:
        with self._request_count_lock:
            if self._max_requests is not None and self._request_count >= self._max_requests:
                raise RuntimeError(
                    f"{self.service_name} request limit reached: {self._max_requests} per run"
                )
            self._request_count += 1

    def _wait_for_request_slot(self) -> None:
        with self._rate_lock:
            now = time.monotonic()
            delay = self._next_request_at - now
            if delay > 0.0:
                time.sleep(delay)
            self._next_request_at = time.monotonic() + self._request_interval_seconds

    def get_bytes(self, url: str, params: dict[str, object]) -> bytes:
        full_url = f"{url}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(full_url, headers={"User-Agent": "Mozilla/5.0"})
        for attempt in range(self.retries):
            self._reserve_request()
            self._wait_for_request_slot()
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    payload = response.read()
                if self.sleep_seconds:
                    time.sleep(self.sleep_seconds)
                return payload
            except urllib.error.HTTPError as exc:
                retryable = exc.code == 429 or 500 <= exc.code <= 599
                if not retryable or attempt + 1 >= self.retries:
                    body = exc.read().decode("utf-8", errors="replace")[:500]
                    raise RuntimeError(f"HTTP {exc.code} from {url}: {body}") from exc
            except (
                urllib.error.URLError,
                TimeoutError,
                ConnectionError,
                http.client.HTTPException,
            ):
                if attempt + 1 >= self.retries:
                    raise
            time.sleep(1.0 + attempt * 2.0)
        raise RuntimeError("unreachable")

    def get_json(self, url: str, params: dict[str, object]) -> dict:
        payload = self.get_bytes(url, params)
        return json.loads(payload.decode("utf-8", errors="replace"))


def _dart_json(client: HttpClient, url: str, params: dict[str, object], key: str) -> dict:
    payload = client.get_json(url, {"crtfc_key": key, **params})
    status = str(payload.get("status", ""))
    if status == "013":
        return payload
    if status != "000":
        raise RuntimeError(f"OpenDART error {status}: {payload.get('message')}")
    return payload


def _data_go_items(payload: dict) -> tuple[list[dict], int]:
    response = payload.get("response", {}) or {}
    header = response.get("header", {}) or {}
    result_code = str(header.get("resultCode", ""))
    if result_code not in {"00", "0", "0000"}:
        raise RuntimeError(
            f"data.go.kr error {result_code}: {header.get('resultMsg')}"
        )
    body = response.get("body", {}) or {}
    items_payload = body.get("items", {}) or {}
    items = items_payload.get("item", []) if isinstance(items_payload, dict) else []
    if isinstance(items, dict):
        items = [items]
    return list(items or []), int(body.get("totalCount") or 0)


def _atomic_write_parquet(frame: pd.DataFrame, path: Path) -> None:
    temp_path = path.with_suffix(f"{path.suffix}.tmp")
    try:
        frame.to_parquet(temp_path, index=False)
        replace_file(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _atomic_write_json(payload: dict, path: Path) -> None:
    temp_path = path.with_suffix(f"{path.suffix}.tmp")
    try:
        temp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        replace_file(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _normalize_stock_issuance(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=STOCK_ISSUANCE_COLUMNS)
    unexpected_columns = sorted(set(frame.columns) - set(STOCK_ISSUANCE_COLUMNS))
    for column in STOCK_ISSUANCE_COLUMNS:
        if column not in frame.columns:
            frame[column] = ""
    columns = [*STOCK_ISSUANCE_COLUMNS, *unexpected_columns]
    for column in columns:
        frame[column] = frame[column].fillna("").astype(str).str.strip()
    return frame[columns].reset_index(drop=True)


def _stock_issuance_identity_stats(frame: pd.DataFrame) -> dict[str, int]:
    numeric = {
        column: pd.to_numeric(frame[column], errors="coerce")
        for column in [
            "acmlIssuStckTcnt",
            "acmlDcrsStckTcnt",
            "maxIssuStckTcnt",
            "trsstcCnt",
            "otsstcCnt",
        ]
    }
    issuance_identity_mask = (
        numeric["acmlIssuStckTcnt"].notna()
        & numeric["acmlDcrsStckTcnt"].notna()
        & numeric["maxIssuStckTcnt"].notna()
    )
    issuance_identity_failures = int(
        (
            numeric["acmlIssuStckTcnt"][issuance_identity_mask]
            - numeric["acmlDcrsStckTcnt"][issuance_identity_mask]
            != numeric["maxIssuStckTcnt"][issuance_identity_mask]
        ).sum()
    )
    outstanding_identity_mask = (
        numeric["maxIssuStckTcnt"].notna()
        & numeric["trsstcCnt"].notna()
        & numeric["otsstcCnt"].notna()
    )
    outstanding_identity_failures = int(
        (
            numeric["maxIssuStckTcnt"][outstanding_identity_mask]
            - numeric["trsstcCnt"][outstanding_identity_mask]
            != numeric["otsstcCnt"][outstanding_identity_mask]
        ).sum()
    )
    return {
        "issuance_identity_checked_rows": int(issuance_identity_mask.sum()),
        "issuance_identity_failures": issuance_identity_failures,
        "outstanding_identity_checked_rows": int(outstanding_identity_mask.sum()),
        "outstanding_identity_failures": outstanding_identity_failures,
    }


def _stock_issuance_stats(
    frame: pd.DataFrame,
    *,
    expected_year_counts: dict[int, int] | None = None,
) -> dict:
    if frame.empty:
        year_rows: dict[str, int] = {}
        identity_by_year: dict[str, dict[str, int]] = {}
    else:
        year_rows = {
            str(year): int(count)
            for year, count in frame["bizYear"].value_counts().sort_index().items()
        }
        identity_by_year = {
            str(year): _stock_issuance_identity_stats(group)
            for year, group in frame.groupby("bizYear", sort=True)
        }
    missing_key_rows = (
        int(frame[STOCK_ISSUANCE_KEY_COLUMNS].eq("").any(axis=1).sum())
        if not frame.empty
        else 0
    )
    duplicate_key_rows = (
        int(frame.duplicated(STOCK_ISSUANCE_KEY_COLUMNS, keep=False).sum())
        if not frame.empty
        else 0
    )
    identity_stats = _stock_issuance_identity_stats(frame)

    return {
        "rows": int(len(frame)),
        "companies": int(frame["corpSeNo"].nunique()) if not frame.empty else 0,
        "year_rows": year_rows,
        "expected_year_rows": {
            str(year): int(count)
            for year, count in sorted((expected_year_counts or {}).items())
        },
        "missing_key_rows": missing_key_rows,
        "duplicate_key_rows": duplicate_key_rows,
        **identity_stats,
        "identity_by_year": identity_by_year,
    }


def _fetch_stock_issuance_disclosures(
    *,
    client: HttpClient,
    data_key: str,
    start_year: int,
    end_year: int,
) -> tuple[pd.DataFrame, dict[int, int]]:
    rows: list[dict] = []
    expected_year_counts: dict[int, int] = {}
    page_size = 10000
    for year in range(start_year, end_year + 1):
        year_rows: list[dict] = []
        page = 1
        expected_total: int | None = None
        while True:
            page_rows, total_count = _data_go_items(
                client.get_json(
                    DATA_GO_STOCK_ISSUANCE_URL,
                    {
                        "serviceKey": data_key,
                        "resultType": "json",
                        "pageNo": page,
                        "numOfRows": page_size,
                        "bizYear": year,
                    },
                )
            )
            if expected_total is None:
                expected_total = total_count
            elif total_count != expected_total:
                raise RuntimeError(
                    "Stock-issuance totalCount changed during pagination: "
                    f"year={year} expected={expected_total} observed={total_count}"
                )
            year_rows.extend(page_rows)
            if len(year_rows) >= total_count:
                break
            if not page_rows:
                raise RuntimeError(
                    "Stock-issuance pagination ended before totalCount: "
                    f"year={year} fetched={len(year_rows)} expected={total_count}"
                )
            page += 1
        if len(year_rows) != int(expected_total or 0):
            raise RuntimeError(
                "Stock-issuance row count differs from totalCount: "
                f"year={year} fetched={len(year_rows)} expected={expected_total}"
            )
        expected_year_counts[year] = int(expected_total or 0)
        rows.extend(year_rows)
        print(
            f"data.go.kr stock issuance progress: {year} "
            f"rows={len(year_rows)} pages={page}"
        )

    frame = _normalize_stock_issuance(pd.DataFrame(rows))
    stats = _stock_issuance_stats(
        frame, expected_year_counts=expected_year_counts
    )
    if stats["missing_key_rows"]:
        raise ValueError(
            "Stock-issuance disclosures contain rows with an incomplete primary key: "
            f"{stats['missing_key_rows']}"
        )
    if stats["duplicate_key_rows"]:
        raise ValueError(
            "Stock-issuance disclosures contain duplicate primary keys: "
            f"{stats['duplicate_key_rows']}"
        )
    if stats["issuance_identity_failures"] or stats["outstanding_identity_failures"]:
        print(
            "warning: stock-issuance source quantity identities differ: "
            f"issuance={stats['issuance_identity_failures']} "
            f"outstanding={stats['outstanding_identity_failures']}"
        )
    return frame, expected_year_counts


def _mark_source_refreshed(report: dict, *sources: str) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    times = report.setdefault(SOURCE_REFRESH_KEY, {})
    for source in sources:
        times[source] = now


def _record_source_time(raw_dir: Path, source: str) -> None:
    """Record right after the source file is saved, so a run that fails later still
    leaves the report matching the files on disk."""
    report_path = raw_dir / REPORT_FILE
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
    else:
        report = {"created_at": datetime.now().isoformat(timespec="seconds")}
    _mark_source_refreshed(report, source)
    _atomic_write_json(report, report_path)


def _update_stock_issuance_report(
    *,
    raw_dir: Path,
    stats: dict,
    request_count: int,
) -> None:
    report_path = raw_dir / REPORT_FILE
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
    else:
        report = {"created_at": datetime.now().isoformat(timespec="seconds")}
    report["updated_at"] = datetime.now().isoformat(timespec="seconds")
    report["stock_issuance"] = {
        **stats,
        "api_requests_this_run": int(request_count),
    }
    outputs = report.setdefault("outputs", {})
    outputs["stock_issuance_disclosures"] = str(raw_dir / STOCK_ISSUANCE_FILE)
    _atomic_write_json(report, report_path)


def _normalize_stock_dividends(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=STOCK_DIVIDEND_COLUMNS)
    unexpected_columns = sorted(set(frame.columns) - set(STOCK_DIVIDEND_COLUMNS))
    for column in STOCK_DIVIDEND_COLUMNS:
        if column not in frame.columns:
            frame[column] = ""
    columns = [*STOCK_DIVIDEND_COLUMNS, *unexpected_columns]
    for column in columns:
        frame[column] = frame[column].fillna("").astype(str).str.strip()
    return frame[columns].reset_index(drop=True)


def _stock_dividend_stats(frame: pd.DataFrame) -> dict[str, object]:
    if frame.empty:
        return {
            "rows": 0,
            "securities": 0,
            "companies": 0,
            "snapshot_dates": [],
            "missing_key_rows": 0,
            "duplicate_key_rows": 0,
            "common_share_rows": 0,
            "cash_event_rows": 0,
            "usable_cash_payment_rows": 0,
            "usable_cash_payment_securities": 0,
            "payment_date_start": None,
            "payment_date_end": None,
        }

    amount = pd.to_numeric(frame["stckGenrDvdnAmt"], errors="coerce")
    payment_date = pd.to_datetime(
        frame["cashDvdnPayDt"], format="%Y%m%d", errors="coerce"
    )
    common_share = frame["scrsItmsKcd"].eq("0101")
    cash_event = frame["stckDvdnRcd"].isin({"02", "03"})
    usable = common_share & cash_event & amount.gt(0.0) & payment_date.notna()
    usable_payment_dates = payment_date[usable]

    return {
        "rows": int(len(frame)),
        "securities": int(frame["isinCd"].nunique()),
        "companies": int(frame["crno"].replace("", pd.NA).nunique()),
        "snapshot_dates": sorted(frame["basDt"].dropna().unique().tolist()),
        "missing_key_rows": int(
            frame[STOCK_DIVIDEND_REQUIRED_KEY_COLUMNS].eq("").any(axis=1).sum()
        ),
        "duplicate_key_rows": int(
            frame.duplicated(STOCK_DIVIDEND_KEY_COLUMNS, keep=False).sum()
        ),
        "common_share_rows": int(common_share.sum()),
        "cash_event_rows": int(cash_event.sum()),
        "usable_cash_payment_rows": int(usable.sum()),
        "usable_cash_payment_securities": int(
            frame.loc[usable, "isinCd"].nunique()
        ),
        "payment_date_start": (
            usable_payment_dates.min().date().isoformat()
            if not usable_payment_dates.empty
            else None
        ),
        "payment_date_end": (
            usable_payment_dates.max().date().isoformat()
            if not usable_payment_dates.empty
            else None
        ),
    }


def _fetch_stock_dividends(
    *,
    client: HttpClient,
    data_key: str,
) -> pd.DataFrame:
    rows: list[dict] = []
    page_size = 10000
    page = 1
    expected_total: int | None = None
    while True:
        page_rows, total_count = _data_go_items(
            client.get_json(
                DATA_GO_STOCK_DIVIDEND_URL,
                {
                    "serviceKey": data_key,
                    "resultType": "json",
                    "pageNo": page,
                    "numOfRows": page_size,
                },
            )
        )
        if expected_total is None:
            expected_total = total_count
        elif total_count != expected_total:
            raise RuntimeError(
                "Stock-dividend totalCount changed during pagination: "
                f"expected={expected_total} observed={total_count}"
            )
        rows.extend(page_rows)
        print(
            "data.go.kr stock dividend progress: "
            f"{len(rows)}/{int(expected_total or 0)}"
        )
        if len(rows) >= int(expected_total or 0):
            break
        if not page_rows:
            raise RuntimeError(
                "Stock-dividend pagination ended before totalCount: "
                f"fetched={len(rows)} expected={expected_total}"
            )
        page += 1

    if len(rows) != int(expected_total or 0):
        raise RuntimeError(
            "Stock-dividend row count differs from totalCount: "
            f"fetched={len(rows)} expected={expected_total}"
        )

    frame = _normalize_stock_dividends(pd.DataFrame(rows))
    stats = _stock_dividend_stats(frame)
    if stats["missing_key_rows"]:
        raise ValueError(
            "Stock-dividend history contains rows with an incomplete primary key: "
            f"{stats['missing_key_rows']}"
        )
    if stats["duplicate_key_rows"]:
        raise ValueError(
            "Stock-dividend history contains duplicate primary keys: "
            f"{stats['duplicate_key_rows']}"
        )
    return frame


STOCK_DIVIDEND_RETENTION_RULE = (
    "an earlier row is kept when the fetched history has no row with its "
    "isinCd, dvdnBasDt and stckDvdnRcd (DATA-026)"
)


def _merge_stock_dividends(
    existing: pd.DataFrame, fetched: pd.DataFrame
) -> tuple[pd.DataFrame, dict[str, int]]:
    """The fetched history plus the earlier rows it no longer has (DATA-026).

    data.go.kr drops the history of securities that left the market, so replacing the
    file erased delisted companies' dividends. Rows the source corrected keep only the
    fetched version: a row whose payment date was filled in later shares isinCd,
    dvdnBasDt and stckDvdnRcd with its earlier version.
    """
    if existing.empty:
        return fetched, {"retained_rows": 0, "retained_securities": 0}
    existing = _normalize_stock_dividends(existing.copy())
    keys = STOCK_DIVIDEND_REQUIRED_KEY_COLUMNS
    fetched_keys = pd.MultiIndex.from_frame(fetched[keys])
    retained = existing[~pd.MultiIndex.from_frame(existing[keys]).isin(fetched_keys)]
    merged = _normalize_stock_dividends(pd.concat([fetched, retained], ignore_index=True))
    duplicates = int(merged.duplicated(STOCK_DIVIDEND_KEY_COLUMNS, keep=False).sum())
    if duplicates:
        raise ValueError(
            f"Merged stock-dividend history contains duplicate primary keys: {duplicates}"
        )
    return merged, {
        "retained_rows": len(retained.index),
        "retained_securities": int(retained["isinCd"].nunique()),
    }


def _update_stock_dividend_report(
    *,
    raw_dir: Path,
    stats: dict[str, object],
    request_count: int,
    retention: dict[str, int] | None = None,
) -> None:
    report_path = raw_dir / REPORT_FILE
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
    else:
        report = {"created_at": datetime.now().isoformat(timespec="seconds")}
    report["updated_at"] = datetime.now().isoformat(timespec="seconds")
    report["stock_dividends"] = {
        **stats,
        "api_requests_this_run": int(request_count),
        "availability_basis": "cash payment date",
        "source": DATA_GO_STOCK_DIVIDEND_URL,
    }
    if retention is not None:
        report["stock_dividends"]["retained_from_earlier"] = {
            **retention,
            "rule": STOCK_DIVIDEND_RETENTION_RULE,
        }
    outputs = report.setdefault("outputs", {})
    outputs["stock_dividends"] = str(raw_dir / STOCK_DIVIDEND_FILE)
    _atomic_write_json(report, report_path)


class OpenDartLimitReached(RuntimeError):
    """OpenDART returned status 020 (request limit exceeded)."""


# Statuses stored permanently; anything else is retried on the next run.
XBRL_FINAL_STATUSES = {"ok", "no_data", "no_file", "invalid_zip", "parse_error", "no_statement"}


def _summary_periods_for_xbrl(corp_map: pd.DataFrame, summary: pd.DataFrame) -> pd.DataFrame:
    """Company periods present in the summary, with the statement the cache build selects."""
    columns = ["crno", "bizYear", "basDt", "fnclDcd", *sorted(XBRL_FILL_SUMMARY_COLUMNS)]
    missing = set(columns) - set(summary.columns)
    if missing:
        raise ValueError(f"Financial summary cache is missing columns: {sorted(missing)}")
    selected = summary[columns].copy()
    for column in columns:
        selected[column] = selected[column].fillna("").astype(str).str.strip()
    selected = selected[selected["fnclDcd"].isin({"110", "120"})].copy()
    selected["basDt"] = selected["basDt"].str.replace(r"\D", "", regex=True)
    selected = selected[selected["basDt"].str.len().eq(8) & selected["crno"].astype(bool)].copy()
    selected["statement_preference"] = selected["fnclDcd"].map({"110": 0, "120": 1})
    selected = selected.sort_values(
        ["crno", "bizYear", "basDt", "statement_preference"]
    ).drop_duplicates(["crno", "bizYear", "basDt"], keep="first")
    mapping = corp_map[["corp_code", "jurir_no"]].copy()
    for column in mapping.columns:
        mapping[column] = mapping[column].fillna("").astype(str).str.strip()
    mapping = mapping[mapping["corp_code"].astype(bool) & mapping["jurir_no"].astype(bool)]
    mapping = mapping.drop_duplicates("jurir_no", keep="last")
    selected = selected.merge(mapping, left_on="crno", right_on="jurir_no", how="inner")
    selected["period_ym"] = selected["basDt"].str.slice(0, 6)
    summary_missing = pd.Series(False, index=selected.index)
    for column in XBRL_FILL_SUMMARY_COLUMNS:
        text = selected[column].str.replace(",", "", regex=False).str.replace(
            r"^\((.*)\)$", r"\1", regex=True
        )
        number = pd.to_numeric(text, errors="coerce")
        summary_missing |= number.isna() | number.eq(0.0)
    selected["summary_missing"] = summary_missing
    return selected.drop_duplicates(["corp_code", "period_ym"], keep="first")[
        ["corp_code", "period_ym", "basDt", "fnclDcd", "summary_missing"]
    ]


def _xbrl_targets(
    corp_map: pd.DataFrame, disclosures: pd.DataFrame, summary: pd.DataFrame
) -> pd.DataFrame:
    """Annual filings whose XBRL is needed by the versioned cache build.

    earlier_version: every filing before the final one of a period (original
    and intermediate corrections); the final values come from the summary.
    final_missing_items: the final filing when the summary has a missing or
    zero item among XBRL_FILL_SUMMARY_COLUMNS.
    final_multi_period_year: the final filing of a period that follows another
    period in the same calendar year; the cache build does not use that summary
    row (DATA-025) and takes point-in-time items from this XBRL.
    """
    versions = annual_filing_versions(disclosures)
    periods = _summary_periods_for_xbrl(corp_map, summary)
    merged = versions.merge(periods, on=["corp_code", "period_ym"], how="inner")
    multi = multi_period_year_periods(versions)
    multi_period = pd.Series(
        [key in multi for key in zip(merged["corp_code"], merged["period_ym"])], index=merged.index
    )
    wanted = ~merged["is_final"] | merged["summary_missing"] | multi_period
    targets = merged[wanted].copy()
    targets["reason"] = targets["is_final"].map(
        {False: "earlier_version", True: "final_missing_items"}
    )
    targets.loc[targets["is_final"] & multi_period.loc[targets.index], "reason"] = "final_multi_period_year"
    return targets[["rcept_no", "corp_code", "period_ym", "basDt", "reason"]].reset_index(drop=True)


def _dart_payload_status(payload: bytes) -> str:
    text = payload.decode("utf-8", errors="replace").strip()
    try:
        return str(json.loads(text).get("status", ""))
    except (ValueError, AttributeError):
        pass
    try:
        return str(ET.fromstring(text).findtext("status") or "")
    except ET.ParseError:
        return ""


def _store_linkbases(linkbase_dir: Path | None, rcept_no: str, payload: bytes) -> None:
    if linkbase_dir is None:
        return
    stored = linkbases_from_zip(payload)
    if stored is None:
        return
    linkbase_dir.mkdir(parents=True, exist_ok=True)
    temp_path = linkbase_dir / f"{rcept_no}.zip.tmp"
    try:
        temp_path.write_bytes(stored)
        replace_file(temp_path, linkbase_dir / f"{rcept_no}.zip")
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _fetch_xbrl_instance(
    client: HttpClient,
    key: str,
    rcept_no: str,
    reprt_code: str = ANNUAL_REPORT_CODE,
    *,
    linkbase_dir: Path | None = None,
) -> tuple[str, bytes | None]:
    """(status, instance) of a filing's fnlttXbrl zip; with linkbase_dir its linkbases are
    stored there too (_store_linkbases)."""
    payload = client.get_bytes(
        DART_XBRL_URL,
        {"crtfc_key": key, "rcept_no": rcept_no, "reprt_code": reprt_code},
    )
    if payload[:2] == b"PK":
        instance = instance_from_zip(payload)
        if instance is not None:
            _store_linkbases(linkbase_dir, rcept_no, payload)
        return ("ok", instance) if instance is not None else ("invalid_zip", None)
    status = _dart_payload_status(payload)
    if status == "020":
        raise OpenDartLimitReached("OpenDART request limit exceeded (status 020)")
    if status == "013":
        return "no_data", None
    if status == "014":
        return "no_file", None
    raise RuntimeError(f"OpenDART fnlttXbrl status {status or 'unknown'} for {rcept_no}")


def _xbrl_rows(target: dict, status: str, instance: bytes | None, fetched_at: str) -> list[dict]:
    base = {
        "rcept_no": target["rcept_no"],
        "corp_code": target["corp_code"],
        "period_ym": target["period_ym"],
        "basDt": target["basDt"],
        "fetched_at": fetched_at,
    }
    if status != "ok" or instance is None:
        return [{**base, "statement": "", "status": status}]
    prior_end = _one_year_earlier(target["basDt"])
    try:
        parsed = parse_annual_instance(instance, target["basDt"])
        prior = parse_annual_instance(instance, prior_end) if prior_end else {}
    except (ET.ParseError, ValueError):
        return [{**base, "statement": "", "status": "parse_error"}]
    if not parsed:
        return [{**base, "statement": "", "status": "no_statement"}]
    rows = []
    for statement, values in sorted(parsed.items()):
        row = {**base, "statement": statement, "status": "ok", "prior_end": prior_end}
        for column in XBRL_ITEM_COLUMNS:
            row[column] = values[column][0] if column in values else None
        prior_values = prior.get(statement, {})
        for column in XBRL_ITEM_COLUMNS:
            row[f"{column}_prior"] = prior_values[column][0] if column in prior_values else None
        row["tags"] = json.dumps(
            {column: tag for column, (_, tag) in values.items()}, sort_keys=True
        )
        rows.append(row)
    return rows


def _normalize_xbrl_values(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.reindex(columns=XBRL_VALUE_COLUMNS).copy()
    for column in XBRL_VALUE_COLUMNS:
        if column in XBRL_NUMBER_COLUMNS:
            out[column] = pd.to_numeric(out[column], errors="coerce").astype("float64")
        else:
            out[column] = out[column].fillna("").astype(str)
    return out.sort_values(["rcept_no", "statement"]).reset_index(drop=True)


def _xbrl_stats(targets: pd.DataFrame, values: pd.DataFrame) -> dict[str, object]:
    per_filing = values.drop_duplicates("rcept_no")
    covered = targets["rcept_no"].isin(set(values["rcept_no"]))
    return {
        "targets": int(len(targets)),
        "targets_by_reason": {
            str(key): int(count) for key, count in targets["reason"].value_counts().items()
        },
        "targets_done": int(covered.sum()),
        "targets_pending": int((~covered).sum()),
        "filings_by_status": {
            str(key): int(count) for key, count in per_filing["status"].value_counts().items()
        },
        "ok_statement_rows": int(values["status"].eq("ok").sum()),
    }


def _update_xbrl_versions(
    *,
    client: HttpClient,
    dart_key: str,
    raw_dir: Path,
    corp_map: pd.DataFrame,
    disclosures: pd.DataFrame,
    summary: pd.DataFrame,
    workers: int,
    checkpoint_every: int,
    reparse: bool,
) -> dict[str, object]:
    """Download and parse annual-report XBRL needed for versioned fundamentals.

    Instances are kept gzip-compressed so the parser can be re-run (reparse)
    without API calls. Filings already stored with a final status are skipped.
    """
    values_path = raw_dir / XBRL_VALUES_FILE
    instance_dir = raw_dir / XBRL_INSTANCE_DIR
    instance_dir.mkdir(parents=True, exist_ok=True)
    targets = _xbrl_targets(corp_map, disclosures, summary)
    target_records = {row["rcept_no"]: row for row in targets.to_dict("records")}
    existing = (
        _normalize_xbrl_values(pd.read_parquet(values_path))
        if values_path.exists()
        else _normalize_xbrl_values(pd.DataFrame(columns=XBRL_VALUE_COLUMNS))
    )
    existing = existing[existing["status"].isin(XBRL_FINAL_STATUSES)]

    if reparse:
        reparsed: list[dict] = []
        for rcept_no, target in target_records.items():
            path = instance_dir / f"{rcept_no}.xbrl.gz"
            if path.exists():
                reparsed.extend(
                    _xbrl_rows(target, "ok", gzip.decompress(path.read_bytes()), "reparsed")
                )
        reparsed_frame = _normalize_xbrl_values(pd.DataFrame(reparsed, columns=XBRL_VALUE_COLUMNS))
        existing = pd.concat(
            [existing[~existing["rcept_no"].isin(set(reparsed_frame["rcept_no"]))], reparsed_frame],
            ignore_index=True,
        )
        print(f"xbrl reparsed filings: {reparsed_frame['rcept_no'].nunique()}")

    done = set(existing["rcept_no"])
    pending = [target_records[r] for r in targets["rcept_no"] if r not in done]
    print(f"xbrl targets: {len(targets)} done: {len(done & set(target_records))} pending: {len(pending)}")

    new_rows: list[dict] = []
    stop_reason = ""
    stop = Event()
    rows_lock = Lock()

    def fetch(target: dict) -> list[dict] | None:
        if stop.is_set():
            return None
        status, instance = _fetch_xbrl_instance(
            client, dart_key, target["rcept_no"], linkbase_dir=raw_dir / XBRL_LINKBASE_DIR
        )
        if instance is not None:
            (instance_dir / f"{target['rcept_no']}.xbrl.gz").write_bytes(gzip.compress(instance))
        return _xbrl_rows(target, status, instance, datetime.now().isoformat(timespec="seconds"))

    def checkpoint() -> None:
        with rows_lock:
            frame = pd.concat(
                [existing, _normalize_xbrl_values(pd.DataFrame(new_rows, columns=XBRL_VALUE_COLUMNS))],
                ignore_index=True,
            )
        _atomic_write_parquet(_normalize_xbrl_values(frame), values_path)

    completed = 0
    with ThreadPoolExecutor(max_workers=max(int(workers), 1)) as executor:
        futures = [executor.submit(fetch, target) for target in pending]
        for future in as_completed(futures):
            try:
                rows = future.result()
            except OpenDartLimitReached as exc:
                stop.set()
                stop_reason = str(exc)
                continue
            except RuntimeError as exc:
                if "request limit reached" in str(exc):
                    stop.set()
                    stop_reason = str(exc)
                    continue
                print(f"xbrl fetch failed (retried next run): {exc}")
                continue
            if rows is None:
                continue
            with rows_lock:
                new_rows.extend(rows)
            completed += 1
            if checkpoint_every > 0 and completed % checkpoint_every == 0:
                checkpoint()
                print(f"xbrl checkpoint: {completed}/{len(pending)}")
    checkpoint()
    values = _normalize_xbrl_values(pd.read_parquet(values_path))
    stats = _xbrl_stats(targets, values)
    stats["fetched_this_run"] = completed
    stats["stop_reason"] = stop_reason
    print(f"saved: {values_path} filings={values['rcept_no'].nunique()}")
    print("xbrl_versions:", stats)
    return stats


def _linkbase_targets(raw_dir: Path) -> tuple[list[tuple[str, str]], dict[str, int]]:
    """(rcept_no, reprt_code) of stored instances without stored linkbases. The report code
    comes from the values files: annual XBRL values are 11011, quarterly XBRL rows carry it."""
    instance_dir = raw_dir / XBRL_INSTANCE_DIR
    linkbase_dir = raw_dir / XBRL_LINKBASE_DIR
    codes: dict[str, str] = {}
    quarterly_path = raw_dir / QUARTERLY_VALUES_FILE
    if quarterly_path.exists():
        quarterly = pd.read_parquet(quarterly_path, columns=["rcept_no", "reprt_code", "source"])
        quarterly = quarterly[quarterly["source"].eq("xbrl")].drop_duplicates("rcept_no")
        codes.update(zip(quarterly["rcept_no"].astype(str), quarterly["reprt_code"].astype(str), strict=True))
    annual_path = raw_dir / XBRL_VALUES_FILE
    if annual_path.exists():
        for rcept_no in pd.read_parquet(annual_path, columns=["rcept_no"])["rcept_no"].astype(str).unique():
            codes[rcept_no] = ANNUAL_REPORT_CODE
    stored = {path.name[: -len(".xbrl.gz")] for path in instance_dir.glob("*.xbrl.gz")}
    done = {path.stem for path in linkbase_dir.glob("*.zip")} if linkbase_dir.exists() else set()
    pending = sorted(stored - done)
    targets = [(rcept_no, codes[rcept_no]) for rcept_no in pending if rcept_no in codes]
    stats = {"instances": len(stored), "done": len(stored & done), "pending": len(targets),
             "pending_without_report_code": len(pending) - len(targets)}
    return targets, stats


def _update_xbrl_linkbases(*, client: HttpClient, dart_key: str, raw_dir: Path, workers: int) -> dict[str, object]:
    """Download the linkbases of stored instances that have none yet (fnlttXbrl again; the
    stored instance is not replaced). Stops at the request limit; the next run continues."""
    targets, stats = _linkbase_targets(raw_dir)
    print(f"xbrl linkbases: {stats}")
    linkbase_dir = raw_dir / XBRL_LINKBASE_DIR
    stop = Event()
    counts = {"ok": 0, "not_zip": 0, "failed": 0}
    stop_reason = ""

    def fetch(target: tuple[str, str]) -> str:
        if stop.is_set():
            return "skipped"
        rcept_no, reprt_code = target
        payload = client.get_bytes(
            DART_XBRL_URL, {"crtfc_key": dart_key, "rcept_no": rcept_no, "reprt_code": reprt_code}
        )
        if payload[:2] != b"PK":
            if _dart_payload_status(payload) == "020":
                raise OpenDartLimitReached("OpenDART request limit exceeded (status 020)")
            return "not_zip"
        _store_linkbases(linkbase_dir, rcept_no, payload)
        return "ok"

    completed = 0
    with ThreadPoolExecutor(max_workers=max(int(workers), 1)) as executor:
        futures = [executor.submit(fetch, target) for target in targets]
        for future in as_completed(futures):
            try:
                result = future.result()
            except OpenDartLimitReached as exc:
                stop.set()
                stop_reason = str(exc)
                continue
            except RuntimeError as exc:
                if "request limit reached" in str(exc):
                    stop.set()
                    stop_reason = str(exc)
                    continue
                counts["failed"] += 1
                print(f"xbrl linkbase fetch failed (retried next run): {exc}")
                continue
            if result not in counts:
                continue
            counts[result] += 1
            completed += 1
            if completed % 500 == 0:
                print(f"xbrl linkbases: {completed}/{len(targets)} {counts}")
    _, after = _linkbase_targets(raw_dir)
    stats = {**stats, **{f"fetched_{key}": value for key, value in counts.items()},
             "pending_after": after["pending"], "stop_reason": stop_reason}
    print(f"xbrl linkbases done: {stats}")
    return stats


def _update_xbrl_report(*, raw_dir: Path, stats: dict, request_count: int) -> None:
    report_path = raw_dir / REPORT_FILE
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
    else:
        report = {"created_at": datetime.now().isoformat(timespec="seconds")}
    report["updated_at"] = datetime.now().isoformat(timespec="seconds")
    # Complete only when every version in the current disclosure list was fetched.
    if int(stats.get("targets_pending", 1)) == 0:
        _mark_source_refreshed(report, "xbrl_versions")
    report["xbrl_versions"] = {**stats, "api_requests_this_run": int(request_count)}
    outputs = report.setdefault("outputs", {})
    outputs["xbrl_values"] = str(raw_dir / XBRL_VALUES_FILE)
    outputs["xbrl_instances"] = str(raw_dir / XBRL_INSTANCE_DIR)
    _atomic_write_json(report, report_path)


_DATE_PATTERN = re.compile(r"(\d{4})\.(\d{2})\.(\d{2})")


def _amount(value: object) -> float:
    text = str(value if value is not None else "").replace(",", "").strip()
    if text in {"", "-"}:
        return float("nan")
    try:
        return float(text)
    except ValueError:
        return float("nan")


def _period_dates(text: object) -> tuple[str, str]:
    """(start, end) as YYYYMMDD from thstrm_dt ("YYYY.MM.DD 현재" has no start)."""
    dates = ["".join(parts) for parts in _DATE_PATTERN.findall(str(text or ""))]
    if not dates:
        return "", ""
    if len(dates) == 1:
        return "", dates[0]
    return dates[0], dates[-1]


def _account_order(record: dict) -> int:
    try:
        return int(str(record.get("ord") or "").strip())
    except ValueError:
        return 1_000_000


def _multi_account_values(records: list[dict], fetched_at: str) -> pd.DataFrame:
    """fnlttMultiAcnt rows -> QUARTERLY_VALUE_COLUMNS rows (one per filing and statement).

    Quarterly reports: thstrm_amount is the quarter's three months and
    thstrm_add_amount the fiscal year to date (Q1 without it uses the quarter).
    Annual reports: thstrm_amount is the full year (_ytd); _3m stays empty.
    period_end comes from the balance sheet date; an income-statement end on
    another date marks the row status "period_mismatch".
    The frmtrm_* fields (the filing's comparative column) fill the _prior columns
    the same way: balance sheet at the previous fiscal year end, flow items for
    the same period one year earlier. fetched_at of a record (raw rebuild) wins.
    """
    rows: dict[tuple[str, str], dict] = {}
    ordered = sorted(
        records,
        key=lambda record: (
            str(record.get("rcept_no") or ""),
            str(record.get("fs_div") or ""),
            _account_order(record),
        ),
    )
    for record in ordered:
        statement = STATEMENT_BY_FS_DIV.get(str(record.get("fs_div") or "").strip())
        item = MULTI_ACCOUNT_ITEMS.get(str(record.get("account_nm") or "").strip())
        rcept_no = str(record.get("rcept_no") or "").strip()
        if statement is None or item is None or not rcept_no:
            continue
        code = str(record.get("reprt_code") or "").strip()
        row = rows.get((rcept_no, statement))
        if row is None:
            row = {
                "rcept_no": rcept_no,
                "corp_code": str(record.get("corp_code") or "").strip(),
                "stock_code": str(record.get("stock_code") or "").strip(),
                "bsns_year": str(record.get("bsns_year") or "").strip(),
                "reprt_code": code,
                "statement": statement,
                "period_start": "",
                "period_end": "",
                "prior_balance_date": "",
                "prior_period_end": "",
                "currency": str(record.get("currency") or "").strip(),
                "source": "multi_acnt",
                "status": "ok",
                "fetched_at": str(record.get("fetched_at") or fetched_at),
                "_seen": set(),
            }
            rows[(rcept_no, statement)] = row
        if item in row["_seen"]:
            continue
        row["_seen"].add(item)
        start, end = _period_dates(record.get("thstrm_dt"))
        amount = _amount(record.get("thstrm_amount"))
        prior_end = _period_dates(record.get("frmtrm_dt"))[1]
        prior = _amount(record.get("frmtrm_amount"))
        if item in INSTANT_ITEMS:
            row[item] = amount
            row[f"{item}_prior"] = prior
            if end and not row["period_end"]:
                row["period_end"] = end
            if prior_end and not row["prior_balance_date"]:
                row["prior_balance_date"] = prior_end
            continue
        if code == ANNUAL_REPORT_CODE:
            row[f"{item}_3m"] = float("nan")
            row[f"{item}_ytd"] = amount
            row[f"{item}_prior_3m"] = float("nan")
            row[f"{item}_prior_ytd"] = prior
        else:
            year_to_date = _amount(record.get("thstrm_add_amount"))
            prior_to_date = _amount(record.get("frmtrm_add_amount"))
            if code == Q1_REPORT_CODE:
                year_to_date = amount if math.isnan(year_to_date) else year_to_date
                prior_to_date = prior if math.isnan(prior_to_date) else prior_to_date
            row[f"{item}_3m"] = amount
            row[f"{item}_ytd"] = year_to_date
            row[f"{item}_prior_3m"] = prior
            row[f"{item}_prior_ytd"] = prior_to_date
        if prior_end and not row["prior_period_end"]:
            row["prior_period_end"] = prior_end
        if start and not row["period_start"]:
            row["period_start"] = start
        if end:
            if not row["period_end"]:
                row["period_end"] = end
            elif row["period_end"] != end:
                row["status"] = "period_mismatch"
    for row in rows.values():
        row.pop("_seen")
    return _normalize_quarterly_values(pd.DataFrame(list(rows.values())))


def _normalize_quarterly_values(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.reindex(columns=QUARTERLY_VALUE_COLUMNS).copy()
    for column in QUARTERLY_VALUE_COLUMNS:
        if column in QUARTERLY_NUMBER_COLUMNS:
            out[column] = pd.to_numeric(out[column], errors="coerce").astype("float64")
        else:
            out[column] = out[column].fillna("").astype(str)
    out = out.drop_duplicates(["rcept_no", "statement"], keep="last")
    return out.sort_values(["corp_code", "period_end", "rcept_no", "statement"]).reset_index(drop=True)


def _replace_quarterly_rows(existing: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    """existing with every filing in new replaced by new's rows."""
    if new.empty:
        return existing
    kept = existing[~existing["rcept_no"].isin(set(new["rcept_no"]))]
    return _normalize_quarterly_values(pd.concat([kept, new], ignore_index=True))


def _fetch_multi_accounts(
    client: HttpClient, key: str, corp_codes: list[str], bsns_year: int, reprt_code: str
) -> list[dict]:
    payload = client.get_json(
        DART_MULTI_ACCOUNT_URL,
        {
            "crtfc_key": key,
            "corp_code": ",".join(corp_codes),
            "bsns_year": str(bsns_year),
            "reprt_code": reprt_code,
        },
    )
    status = str(payload.get("status", ""))
    if status == "000":
        return list(payload.get("list") or [])
    if status == "013":
        return []
    if status == "020":
        raise OpenDartLimitReached("OpenDART request limit exceeded (status 020)")
    raise RuntimeError(f"OpenDART fnlttMultiAcnt status {status or 'unknown'}: {payload.get('message')}")


def _multi_account_plan(
    corp_codes: list[str],
    existing: pd.DataFrame,
    *,
    start_year: int,
    end_year: int,
    refresh_years: int,
) -> list[tuple[int, str, list[str]]]:
    """(business year, report code, corp_codes) groups to request.

    Years in the last refresh_years and (year, report) pairs not stored yet are
    requested for every company; older stored pairs only for companies with no
    stored fnlttMultiAcnt row (newly mapped companies).
    """
    multi = existing[existing["source"].eq("multi_acnt")]
    stored = set(zip(multi["bsns_year"], multi["reprt_code"]))
    new_corps = sorted(set(corp_codes) - set(multi["corp_code"]))
    refresh_from = end_year - max(int(refresh_years), 0) + 1
    plan = []
    for year in range(start_year, end_year + 1):
        for code in PERIODIC_REPORT_CODES:
            full = year >= refresh_from or (str(year), code) not in stored
            corps = sorted(corp_codes) if full else new_corps
            if corps:
                plan.append((year, code, corps))
    return plan


def _quarterly_xbrl_targets(values: pd.DataFrame, disclosures: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Quarterly and half-year filings of periods with fnlttMultiAcnt values whose own
    values are not stored yet (earlier versions and corrections filed after the fetch).

    The period (report code, period end, currency) comes from the fnlttMultiAcnt row
    of the same company and period end month.
    """
    versions = quarter_filing_versions(disclosures)
    multi = values[
        values["source"].eq("multi_acnt")
        & values["status"].eq("ok")
        & values["reprt_code"].ne(ANNUAL_REPORT_CODE)
    ].drop_duplicates("rcept_no")
    periods = versions[["rcept_no", "corp_code", "period_ym"]].merge(
        multi[["rcept_no", "stock_code", "bsns_year", "reprt_code", "period_start", "period_end", "currency"]],
        on="rcept_no",
        how="inner",
    )
    matched = periods["period_end"].str.slice(0, 6).eq(periods["period_ym"])
    periods = periods[matched].drop_duplicates(["corp_code", "period_ym"], keep="last")
    candidates = versions.merge(
        periods.drop(columns="rcept_no"), on=["corp_code", "period_ym"], how="inner"
    )
    stored = set(values["rcept_no"])
    targets = candidates[~candidates["rcept_no"].isin(stored)].copy()
    targets["reason"] = targets["is_final"].map({False: "earlier_version", True: "newer_final"})
    stats = {
        "multi_quarter_filings": len(multi),
        "multi_without_disclosure": int((~multi["rcept_no"].isin(set(versions["rcept_no"]))).sum()),
        "multi_period_month_mismatch": int((~matched).sum()),
    }
    columns = [
        "rcept_no", "corp_code", "stock_code", "bsns_year", "reprt_code",
        "period_start", "period_end", "currency", "reason",
    ]
    return targets[columns].reset_index(drop=True), stats


def _one_year_earlier(date: str) -> str:
    """YYYYMMDD one year earlier (Feb 29 -> Feb 28); "" for an empty or bad date."""
    try:
        stamp = pd.Timestamp(date)
    except (ValueError, TypeError):
        return ""
    if pd.isna(stamp):
        return ""
    if stamp.month == 2 and stamp.day == 29:
        stamp = stamp - pd.Timedelta(days=1)
    return stamp.replace(year=stamp.year - 1).strftime("%Y%m%d")


def _prior_balance_date(period_start: str) -> str:
    """Previous fiscal year end: the day before the fiscal year start."""
    try:
        stamp = pd.Timestamp(period_start)
    except (ValueError, TypeError):
        return ""
    return "" if pd.isna(stamp) else (stamp - pd.Timedelta(days=1)).strftime("%Y%m%d")


def _quarterly_xbrl_rows(target: dict, status: str, instance: bytes | None, fetched_at: str) -> list[dict]:
    """Rows of one quarterly or half-year filing read from its XBRL instance.

    Comparative figures come from the same instance: balance-sheet items dated the
    previous fiscal year end and flow items for the period ending one year earlier.
    """
    base = {
        column: target[column]
        for column in (
            "rcept_no", "corp_code", "stock_code", "bsns_year", "reprt_code",
            "period_start", "period_end", "currency",
        )
    }
    base.update(
        {
            "prior_balance_date": _prior_balance_date(target["period_start"]),
            "prior_period_end": _one_year_earlier(target["period_end"]),
            "source": "xbrl",
            "fetched_at": fetched_at,
        }
    )
    if status != "ok" or instance is None:
        return [{**base, "statement": "", "status": status}]
    ytd_days = YTD_DURATION_DAYS.get(target["reprt_code"])
    try:
        if ytd_days is None:
            raise KeyError(target["reprt_code"])
        quarter = parse_instance(instance, target["period_end"], QUARTER_DURATION_DAYS)
        year_to_date = parse_instance(instance, target["period_end"], ytd_days)
        prior_quarter = prior_to_date = prior_balance = {}
        if base["prior_period_end"]:
            prior_quarter = parse_instance(instance, base["prior_period_end"], QUARTER_DURATION_DAYS)
            prior_to_date = parse_instance(instance, base["prior_period_end"], ytd_days)
        if base["prior_balance_date"]:
            prior_balance = parse_instance(instance, base["prior_balance_date"], ANNUAL_DURATION_DAYS)
    except (ET.ParseError, ValueError, KeyError):
        return [{**base, "statement": "", "status": "parse_error"}]
    statements = sorted(set(quarter) | set(year_to_date))
    if not statements:
        return [{**base, "statement": "", "status": "no_statement"}]

    def value(parsed: dict, statement: str, column: str) -> float | None:
        items = parsed.get(statement, {})
        return items[column][0] if column in items else None

    rows = []
    for statement in statements:
        row = {**base, "statement": statement, "status": "ok"}
        for column in FLOW_ITEM_COLUMNS:
            row[f"{column}_3m"] = value(quarter, statement, column)
            row[f"{column}_ytd"] = value(year_to_date, statement, column)
            row[f"{column}_prior_3m"] = value(prior_quarter, statement, column)
            row[f"{column}_prior_ytd"] = value(prior_to_date, statement, column)
        for column in QUARTERLY_INSTANT_COLUMNS:
            current = value(year_to_date, statement, column)
            row[column] = current if current is not None else value(quarter, statement, column)
            row[f"{column}_prior"] = value(prior_balance, statement, column)
        rows.append(row)
    return rows


def _multi_raw_frame(records: list[dict], fetched_at: str) -> pd.DataFrame:
    frame = pd.DataFrame(records).reindex(columns=MULTI_RAW_COLUMNS)
    frame["fetched_at"] = frame["fetched_at"].fillna(fetched_at)
    return frame.fillna("").astype(str)


def _store_multi_raw(path: Path, new: pd.DataFrame) -> None:
    """Keep every filing already stored for this (year, report) unless new has it again."""
    if path.exists() and not new.empty:
        old = pd.read_parquet(path)
        new = pd.concat([old[~old["rcept_no"].isin(set(new["rcept_no"]))], new], ignore_index=True)
    elif path.exists():
        return
    new = new.sort_values(["corp_code", "rcept_no", "fs_div", "sj_div", "ord"], kind="mergesort")
    _atomic_write_parquet(new.reset_index(drop=True), path)


def _rebuild_multi_values(values: pd.DataFrame, raw_multi_dir: Path) -> tuple[pd.DataFrame, int]:
    """values with the fnlttMultiAcnt rows rebuilt from the stored raw responses."""
    rebuilt = 0
    for path in sorted(raw_multi_dir.glob("*.parquet")):
        raw = pd.read_parquet(path)
        values = _replace_quarterly_rows(values, _multi_account_values(raw.to_dict("records"), ""))
        rebuilt += int(raw["rcept_no"].nunique())
    return values, rebuilt


def _quarterly_stats(values: pd.DataFrame, targets: pd.DataFrame, target_stats: dict) -> dict[str, object]:
    multi = values[values["source"].eq("multi_acnt")]
    per_filing = values.drop_duplicates("rcept_no")
    xbrl = per_filing[per_filing["source"].eq("xbrl")]
    years = sorted(set(multi["bsns_year"]) - {""})
    return {
        "rows": len(values),
        "filings": int(per_filing["rcept_no"].nunique()),
        "companies": int(values["corp_code"].nunique()),
        "multi_filings_by_report_code": {
            str(key): int(count)
            for key, count in multi.drop_duplicates("rcept_no")["reprt_code"].value_counts().sort_index().items()
        },
        "multi_business_years": [years[0], years[-1]] if years else [],
        "multi_period_mismatch_rows": int(multi["status"].eq("period_mismatch").sum()),
        "rows_with_prior_balance": int(values["fundamental_total_assets_prior"].notna().sum()),
        "non_krw_filings": int(per_filing["currency"].ne("KRW").sum()),
        "xbrl_filings_by_status": {str(key): int(count) for key, count in xbrl["status"].value_counts().items()},
        "xbrl_targets_pending": len(targets),
        "xbrl_targets_pending_by_reason": {
            str(key): int(count) for key, count in targets["reason"].value_counts().items()
        },
        **target_stats,
    }


def _update_quarterly_values(
    *,
    client: HttpClient,
    xbrl_client: HttpClient,
    dart_key: str,
    raw_dir: Path,
    corp_map: pd.DataFrame,
    disclosures: pd.DataFrame,
    start_year: int,
    end_year: int,
    refresh_years: int,
    workers: int,
    checkpoint_every: int,
    reparse: bool,
) -> dict[str, object]:
    """Quarterly, half-year and annual report values for every mapped company.

    1. fnlttMultiAcnt (100 companies per call) gives the values of the filing that is
       current when requested. A (year, report) group is saved only when all its calls
       succeed, so an interrupted group is requested again on the next run.
    2. Quarterly and half-year filings of the same periods without stored values
       (original filings before a correction, corrections filed later) are read from
       their XBRL (fnlttXbrl), so each version keeps its own values and filing date.
    """
    values_path = raw_dir / QUARTERLY_VALUES_FILE
    instance_dir = raw_dir / XBRL_INSTANCE_DIR
    instance_dir.mkdir(parents=True, exist_ok=True)
    raw_multi_dir = raw_dir / QUARTERLY_MULTI_RAW_DIR
    raw_multi_dir.mkdir(parents=True, exist_ok=True)
    values = (
        _normalize_quarterly_values(pd.read_parquet(values_path))
        if values_path.exists()
        else _normalize_quarterly_values(pd.DataFrame(columns=QUARTERLY_VALUE_COLUMNS))
    )
    # Retry XBRL filings that ended with a transient error.
    values = values[values["source"].eq("multi_acnt") | values["status"].isin(XBRL_FINAL_STATUSES)]
    corp_codes = sorted(set(corp_map["corp_code"].fillna("").astype(str).str.strip()) - {""})
    plan = _multi_account_plan(
        corp_codes, values, start_year=start_year, end_year=end_year, refresh_years=refresh_years
    )
    print(f"quarterly fnlttMultiAcnt groups: {len(plan)} companies: {len(corp_codes)}")

    stop_reason = ""
    failed_groups: list[str] = []
    done_groups = 0
    with ThreadPoolExecutor(max_workers=max(int(workers), 1)) as executor:
        for year, code, corps in plan:
            if stop_reason:
                break
            batches = [corps[i : i + MULTI_ACCOUNT_BATCH] for i in range(0, len(corps), MULTI_ACCOUNT_BATCH)]
            futures = [executor.submit(_fetch_multi_accounts, client, dart_key, batch, year, code) for batch in batches]
            records: list[dict] = []
            failed = False
            for future in as_completed(futures):
                try:
                    records.extend(future.result())
                except OpenDartLimitReached as exc:
                    stop_reason = str(exc)
                    failed = True
                except RuntimeError as exc:
                    if "request limit reached" in str(exc):
                        stop_reason = str(exc)
                    else:
                        print(f"fnlttMultiAcnt {year} {code} failed (retried next run): {exc}")
                    failed = True
            if failed:
                failed_groups.append(f"{year}-{code}")
                continue
            raw = _multi_raw_frame(records, datetime.now().isoformat(timespec="seconds"))
            _store_multi_raw(raw_multi_dir / f"{year}_{code}.parquet", raw)
            values = _replace_quarterly_rows(values, _multi_account_values(raw.to_dict("records"), ""))
            _atomic_write_parquet(values, values_path)
            done_groups += 1
            print(f"quarterly {year} {code}: companies={len(corps)} rows={len(records)} saved filings={values['rcept_no'].nunique()}")

    if reparse:
        values, rebuilt = _rebuild_multi_values(values, raw_multi_dir)
        print(f"quarterly fnlttMultiAcnt rebuilt filings: {rebuilt}")
        stored = values[values["source"].eq("xbrl")].drop_duplicates("rcept_no")
        reparsed: list[dict] = []
        for target in stored.to_dict("records"):
            path = instance_dir / f"{target['rcept_no']}.xbrl.gz"
            if path.exists():
                reparsed.extend(
                    _quarterly_xbrl_rows(target, "ok", gzip.decompress(path.read_bytes()), "reparsed")
                )
        values = _replace_quarterly_rows(values, _normalize_quarterly_values(pd.DataFrame(reparsed)))
        _atomic_write_parquet(values, values_path)
        print(f"quarterly xbrl reparsed filings: {len({row['rcept_no'] for row in reparsed})}")

    targets, target_stats = _quarterly_xbrl_targets(values, disclosures)
    print(f"quarterly xbrl targets: {len(targets)}")
    new_rows: list[dict] = []
    completed = 0
    if not stop_reason and not targets.empty:
        stop = Event()
        rows_lock = Lock()

        def fetch(target: dict) -> list[dict] | None:
            if stop.is_set():
                return None
            status, instance = _fetch_xbrl_instance(
                xbrl_client, dart_key, target["rcept_no"], target["reprt_code"],
                linkbase_dir=raw_dir / XBRL_LINKBASE_DIR,
            )
            if instance is not None:
                (instance_dir / f"{target['rcept_no']}.xbrl.gz").write_bytes(gzip.compress(instance))
            return _quarterly_xbrl_rows(target, status, instance, datetime.now().isoformat(timespec="seconds"))

        def checkpoint() -> pd.DataFrame:
            with rows_lock:
                frame = _normalize_quarterly_values(pd.DataFrame(new_rows))
            merged = _replace_quarterly_rows(values, frame)
            _atomic_write_parquet(merged, values_path)
            return merged

        with ThreadPoolExecutor(max_workers=max(int(workers), 1)) as executor:
            futures = [executor.submit(fetch, target) for target in targets.to_dict("records")]
            for future in as_completed(futures):
                try:
                    rows = future.result()
                except OpenDartLimitReached as exc:
                    stop.set()
                    stop_reason = str(exc)
                    continue
                except RuntimeError as exc:
                    if "request limit reached" in str(exc):
                        stop.set()
                        stop_reason = str(exc)
                        continue
                    print(f"quarterly xbrl fetch failed (retried next run): {exc}")
                    continue
                if rows is None:
                    continue
                with rows_lock:
                    new_rows.extend(rows)
                completed += 1
                if checkpoint_every > 0 and completed % checkpoint_every == 0:
                    checkpoint()
                    print(f"quarterly xbrl checkpoint: {completed}/{len(targets)}")
        values = checkpoint()
        targets, target_stats = _quarterly_xbrl_targets(values, disclosures)

    stats = _quarterly_stats(values, targets, target_stats)
    stats.update(
        {
            "multi_groups_planned": len(plan),
            "multi_groups_saved_this_run": done_groups,
            "multi_groups_failed_this_run": failed_groups,
            "xbrl_fetched_this_run": completed,
            "stop_reason": stop_reason,
        }
    )
    print(f"saved: {values_path} filings={values['rcept_no'].nunique()}")
    print("quarterly:", stats)
    return stats


def _update_quarterly_report(*, raw_dir: Path, stats: dict, request_count: int) -> None:
    report_path = raw_dir / REPORT_FILE
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
    else:
        report = {"created_at": datetime.now().isoformat(timespec="seconds")}
    report["updated_at"] = datetime.now().isoformat(timespec="seconds")
    # Complete only when every group was saved and every filing in the current list has values.
    if (
        not stats.get("stop_reason")
        and not stats.get("multi_groups_failed_this_run")
        and int(stats.get("xbrl_targets_pending", 1)) == 0
    ):
        _mark_source_refreshed(report, "quarterly")
    report["quarterly"] = {**stats, "api_requests_this_run": int(request_count)}
    outputs = report.setdefault("outputs", {})
    outputs["quarterly_values"] = str(raw_dir / QUARTERLY_VALUES_FILE)
    outputs["quarterly_multi_raw"] = str(raw_dir / QUARTERLY_MULTI_RAW_DIR)
    _atomic_write_json(report, report_path)


def _parse_codes(raw: str) -> set[str] | None:
    codes = {_normalize_code(value) for value in str(raw).split(",") if value.strip()}
    return codes or None


def _load_candidate_codes(close_file: Path, allow_list: set[str] | None) -> set[str]:
    if not close_file.exists():
        raise FileNotFoundError(close_file)
    columns = {_normalize_code(value) for value in pd.read_parquet(close_file).columns}
    if allow_list is not None:
        missing = allow_list - columns
        if missing:
            raise ValueError(f"Requested codes are absent from close cache: {sorted(missing)}")
        columns &= allow_list
    if not columns:
        raise ValueError("No candidate stock codes")
    return columns


def _download_corp_code_map(client: HttpClient, key: str) -> pd.DataFrame:
    payload = client.get_bytes(DART_CORP_CODE_URL, {"crtfc_key": key})
    try:
        with ZipFile(BytesIO(payload)) as archive:
            xml_name = next(name for name in archive.namelist() if name.lower().endswith(".xml"))
            xml_payload = archive.read(xml_name)
    except Exception as exc:
        message = payload.decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"OpenDART corpCode response is not a ZIP file: {message}") from exc

    rows = []
    root = ET.fromstring(xml_payload)
    for item in root.findall(".//list"):
        stock_code = (item.findtext("stock_code") or "").strip()
        corp_code = (item.findtext("corp_code") or "").strip()
        if not stock_code or not corp_code:
            continue
        rows.append(
            {
                "stock_code": _normalize_code(stock_code),
                "corp_code": corp_code,
                "corp_name": (item.findtext("corp_name") or "").strip(),
                "corp_eng_name": (item.findtext("corp_eng_name") or "").strip(),
                "modify_date": (item.findtext("modify_date") or "").strip(),
            }
        )
    frame = pd.DataFrame(rows)
    if frame.empty:
        raise RuntimeError("OpenDART corpCode map is empty")
    return frame.drop_duplicates("stock_code", keep="last").sort_values("stock_code")


def _normalize_dart_corp_code_map(frame: pd.DataFrame) -> pd.DataFrame:
    required = {"stock_code", "corp_code", "corp_name"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"OpenDART company-code cache is missing columns: {sorted(missing)}")
    normalized = frame.copy()
    for column in normalized.columns:
        normalized[column] = normalized[column].fillna("").astype(str)
    normalized["stock_code"] = normalized["stock_code"].map(_normalize_code)
    normalized = normalized[
        normalized["stock_code"].astype(bool) & normalized["corp_code"].astype(bool)
    ]
    if normalized.empty:
        raise ValueError("OpenDART company-code cache is empty")
    return (
        normalized.drop_duplicates("stock_code", keep="last")
        .sort_values("stock_code")
        .reset_index(drop=True)
    )


def _load_or_download_corp_code_map(
    *,
    client: HttpClient,
    dart_key: str,
    cache_path: Path,
    max_age_days: float,
    force_refresh: bool,
) -> pd.DataFrame:
    cached: pd.DataFrame | None = None
    if cache_path.exists():
        cached = _normalize_dart_corp_code_map(pd.read_parquet(cache_path))
        age_days = max(
            (time.time() - cache_path.stat().st_mtime) / (24.0 * 60.0 * 60.0),
            0.0,
        )
        if not force_refresh and age_days <= max(float(max_age_days), 0.0):
            print(
                f"reused: {cache_path} rows={len(cached)} age_days={age_days:.2f}"
            )
            return cached

    try:
        downloaded = _normalize_dart_corp_code_map(
            _download_corp_code_map(client, dart_key)
        )
    except Exception as exc:
        if cached is None:
            raise
        print(
            f"warning: OpenDART company-code refresh failed; reused cache: "
            f"{type(exc).__name__}: {exc}"
        )
        return cached

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    downloaded.to_parquet(cache_path, index=False)
    print(f"saved: {cache_path} rows={len(downloaded)}")
    return downloaded


def _required_raw(path: Path) -> Path:
    if not path.exists():
        raise FileNotFoundError(f"Required raw file is missing: {path}")
    return path


def _read_existing(path: Path, columns: list[str] | None = None) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=columns or [])
    frame = pd.read_parquet(path)
    for column in frame.columns:
        frame[column] = frame[column].fillna("").astype(str)
    return frame


def _fetch_company(
    client: HttpClient,
    key: str,
    stock_code: str,
    corp_code: str,
    corp_name: str,
) -> dict:
    payload = _dart_json(client, DART_COMPANY_URL, {"corp_code": corp_code}, key)
    return {
        "stock_code": stock_code,
        "corp_code": corp_code,
        "corp_name": str(payload.get("corp_name") or corp_name),
        "corp_eng_name": str(payload.get("corp_name_eng") or ""),
        "jurir_no": str(payload.get("jurir_no") or ""),
        "bizr_no": str(payload.get("bizr_no") or ""),
        "corp_cls": str(payload.get("corp_cls") or ""),
        "modify_date": str(payload.get("modify_date") or ""),
        # KSIC industry code from the current company profile (not point-in-time).
        "induty_code": str(payload.get("induty_code") or ""),
    }


def _update_company_industry(
    *,
    client: HttpClient,
    dart_key: str,
    raw_dir: Path,
    workers: int,
    checkpoint_every: int,
) -> dict[str, int]:
    """Fill the corp map's empty induty_code values from the OpenDART company profile.

    Only induty_code changes; rows that already have it are not requested again.
    """
    path = _required_raw(raw_dir / CORP_MAP_FILE)
    corp_map = _read_existing(path)
    if "induty_code" not in corp_map.columns:
        corp_map["induty_code"] = ""
    pending = corp_map.index[
        corp_map["induty_code"].str.strip().eq("") & corp_map["corp_code"].str.strip().ne("")
    ]
    print(f"OpenDART company industry: pending {len(pending)} of {len(corp_map)}")
    failures: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max(int(workers), 1)) as pool:
        futures = {
            pool.submit(
                _dart_json, client, DART_COMPANY_URL, {"corp_code": corp_map.at[row, "corp_code"]}, dart_key
            ): row
            for row in pending
        }
        for completed, future in enumerate(as_completed(futures), start=1):
            row = futures[future]
            try:
                corp_map.at[row, "induty_code"] = str(future.result().get("induty_code") or "")
            except (RuntimeError, OSError, ValueError) as exc:  # request, OpenDART status or JSON errors
                failures[corp_map.at[row, "stock_code"]] = f"{type(exc).__name__}: {exc}"
            if completed % max(int(checkpoint_every), 1) == 0:
                _atomic_write_parquet(corp_map, path)
            if completed % 100 == 0 or completed == len(futures):
                print(f"OpenDART company industry progress: {completed}/{len(futures)}")
    _atomic_write_parquet(corp_map, path)
    if failures:
        examples = dict(sorted(failures.items())[:10])
        raise RuntimeError(
            f"OpenDART company industry lookup failed for {len(failures)} codes; "
            f"completed rows are saved, rerun the same command. examples={examples}"
        )
    filled = corp_map["induty_code"].str.strip().ne("")
    return {"rows": len(corp_map), "requested": len(pending), "with_induty_code": int(filled.sum())}


def _build_corp_map(
    *,
    client: HttpClient,
    dart_key: str,
    dart_map: pd.DataFrame,
    candidate_codes: set[str],
    existing: pd.DataFrame,
    workers: int,
    checkpoint_path: Path | None = None,
    checkpoint_every: int = 100,
) -> tuple[pd.DataFrame, set[str]]:
    direct = dart_map[dart_map["stock_code"].isin(candidate_codes)].copy()
    excluded = candidate_codes - set(direct["stock_code"])

    preserved_rows: list[dict] = []
    existing_by_code = {}
    if not existing.empty and "stock_code" in existing.columns:
        preserved_rows = [
            row.to_dict()
            for _, row in existing.iterrows()
            if _normalize_code(row.get("stock_code", "")) not in candidate_codes
        ]
        existing_by_code = {
            _normalize_code(row["stock_code"]): row.to_dict()
            for _, row in existing.iterrows()
            if str(row.get("jurir_no", "")).strip()
        }

    rows: list[dict] = preserved_rows
    futures = {}
    failures: dict[str, str] = {}

    def normalized_frame() -> pd.DataFrame:
        frame = pd.DataFrame(rows)
        if frame.empty:
            return frame
        frame["stock_code"] = frame["stock_code"].map(_normalize_code)
        return (
            frame.drop_duplicates("stock_code", keep="last")
            .sort_values("stock_code")
            .reset_index(drop=True)
        )

    def save_checkpoint() -> None:
        if checkpoint_path is None:
            return
        frame = normalized_frame()
        if frame.empty:
            return
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(checkpoint_path, index=False)

    with ThreadPoolExecutor(max_workers=max(int(workers), 1)) as pool:
        for item in direct.to_dict("records"):
            stock_code = _normalize_code(item["stock_code"])
            existing_row = existing_by_code.get(stock_code)
            if existing_row is not None and str(existing_row.get("corp_code", "")) == str(
                item["corp_code"]
            ):
                rows.append(existing_row)
                continue
            future = pool.submit(
                _fetch_company,
                client,
                dart_key,
                stock_code,
                str(item["corp_code"]),
                str(item["corp_name"]),
            )
            futures[future] = stock_code
        completed = 0
        for future in as_completed(futures):
            stock_code = futures[future]
            try:
                rows.append(future.result())
            except Exception as exc:
                failures[stock_code] = f"{type(exc).__name__}: {exc}"
            completed += 1
            if completed % max(int(checkpoint_every), 1) == 0:
                save_checkpoint()
            if completed % 100 == 0 or completed == len(futures):
                print(f"OpenDART company progress: {completed}/{len(futures)}")

    save_checkpoint()
    frame = normalized_frame()
    if frame.empty:
        raise RuntimeError("No stock codes mapped to OpenDART companies")
    mapped_candidate_codes = set(frame["stock_code"]) & candidate_codes
    if not mapped_candidate_codes:
        raise RuntimeError("No requested stock codes mapped to OpenDART companies")
    if failures:
        examples = dict(list(sorted(failures.items()))[:10])
        raise RuntimeError(
            f"OpenDART company lookup failed for {len(failures)} codes after retries; "
            f"checkpoint saved, rerun the same command. examples={examples}"
        )
    return frame, excluded


def _fetch_disclosures_for_company(
    client: HttpClient,
    key: str,
    corp_code: str,
    start_date: str,
    end_date: str,
) -> list[dict]:
    page = 1
    rows: list[dict] = []
    while True:
        payload = _dart_json(
            client,
            DART_LIST_URL,
            {
                "corp_code": corp_code,
                "bgn_de": start_date,
                "end_de": end_date,
                "last_reprt_at": "N",
                "pblntf_ty": "A",
                "pblntf_detail_ty": "A001",
                "sort": "date",
                "sort_mth": "asc",
                "page_no": page,
                "page_count": 100,
            },
            key,
        )
        page_rows = payload.get("list") or []
        rows.extend(page_rows)
        total_page = int(payload.get("total_page") or 0)
        if page >= total_page or not page_rows:
            break
        page += 1
    return rows


def _fetch_initial_disclosures(
    *,
    client: HttpClient,
    dart_key: str,
    corp_codes: list[str],
    start_date: str,
    end_date: str,
    workers: int,
) -> pd.DataFrame:
    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(int(workers), 1)) as pool:
        futures = {
            pool.submit(
                _fetch_disclosures_for_company,
                client,
                dart_key,
                corp_code,
                start_date,
                end_date,
            ): corp_code
            for corp_code in corp_codes
        }
        completed = 0
        for future in as_completed(futures):
            rows.extend(future.result())
            completed += 1
            if completed % 100 == 0 or completed == len(futures):
                print(f"OpenDART disclosure progress: {completed}/{len(futures)}")
    return _normalize_disclosures(pd.DataFrame(rows))


def _disclosure_fetch_start(
    existing: pd.DataFrame,
    corp_codes: set[str],
    *,
    start_year: int,
    overlap_days: int,
) -> pd.Timestamp:
    """Start date of the market-wide disclosure refresh.

    The base is the earliest last filing among this run's companies, so a run over a few
    companies cannot move the start past the gap of the others. Companies whose last filing is
    more than DISCLOSURE_INACTIVE_DAYS before the newest one are treated as no longer filing
    (delisted) and ignored; a list left unrefreshed for longer than that is not recovered.
    """
    floor = pd.Timestamp(f"{start_year}-01-01")
    if existing.empty:
        return floor
    dates = pd.to_datetime(existing["rcept_dt"], format="%Y%m%d", errors="coerce")
    latest = dates.groupby(existing["corp_code"].astype(str)).max().dropna()
    latest = latest[latest.index.isin(corp_codes)]
    if latest.empty:
        return floor
    active = latest[latest >= latest.max() - pd.Timedelta(days=DISCLOSURE_INACTIVE_DAYS)]
    return max(floor, active.min() - pd.Timedelta(days=max(int(overlap_days), 0)))


def _iter_date_windows(start: pd.Timestamp, end: pd.Timestamp, days: int = 90):
    cursor = start.normalize()
    while cursor <= end:
        window_end = min(cursor + pd.Timedelta(days=days - 1), end)
        yield cursor, window_end
        cursor = window_end + pd.Timedelta(days=1)


def _fetch_recent_disclosures(
    *,
    client: HttpClient,
    dart_key: str,
    corp_codes: set[str],
    start: pd.Timestamp,
    end: pd.Timestamp,
    workers: int,
) -> pd.DataFrame:
    rows: list[dict] = []
    for window_start, window_end in _iter_date_windows(start, end):
        common_params = {
            "bgn_de": window_start.strftime("%Y%m%d"),
            "end_de": window_end.strftime("%Y%m%d"),
            "last_reprt_at": "N",
            "pblntf_ty": "A",
            "pblntf_detail_ty": "A001",
            "sort": "date",
            "sort_mth": "asc",
            "page_count": 100,
        }

        def fetch_page(page: int) -> dict:
            return _dart_json(
                client,
                DART_LIST_URL,
                {**common_params, "page_no": page},
                dart_key,
            )

        first_payload = fetch_page(1)
        payloads = [first_payload]
        total_page = int(first_payload.get("total_page") or 0)
        if total_page > 1:
            with ThreadPoolExecutor(max_workers=max(int(workers), 1)) as pool:
                futures = [pool.submit(fetch_page, page) for page in range(2, total_page + 1)]
                payloads.extend(future.result() for future in as_completed(futures))
        for payload in payloads:
            page_rows = payload.get("list") or []
            rows.extend(row for row in page_rows if str(row.get("corp_code")) in corp_codes)
    return _normalize_disclosures(pd.DataFrame(rows))


def _normalize_disclosures(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=DISCLOSURE_COLUMNS)
    for column in DISCLOSURE_COLUMNS:
        if column not in frame.columns:
            frame[column] = ""
        frame[column] = frame[column].fillna("").astype(str)
    frame["stock_code"] = frame["stock_code"].map(
        lambda value: _normalize_code(value) if str(value).strip() else ""
    )
    return frame[DISCLOSURE_COLUMNS].drop_duplicates("rcept_no", keep="last")


def _merge_by_key(existing: pd.DataFrame, fetched: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    if existing.empty:
        return fetched.copy()
    if fetched.empty:
        return existing.copy()
    combined = pd.concat([existing, fetched], ignore_index=True)
    return combined.drop_duplicates(keys, keep="last")


def _fetch_summary_page(
    client: HttpClient,
    data_key: str,
    *,
    year: int,
    page: int,
    crno: str = "",
) -> tuple[list[dict], int]:
    params: dict[str, object] = {
        "serviceKey": data_key,
        "resultType": "json",
        "pageNo": page,
        "numOfRows": 10000,
        "bizYear": year,
    }
    if crno:
        params["crno"] = crno
    return _data_go_items(client.get_json(DATA_GO_SUMMARY_URL, params))


def _fetch_summary_for_year(
    client: HttpClient,
    data_key: str,
    year: int,
    allowed_crnos: set[str],
) -> list[dict]:
    rows: list[dict] = []
    page = 1
    while True:
        page_rows, total_count = _fetch_summary_page(
            client, data_key, year=year, page=page
        )
        rows.extend(row for row in page_rows if str(row.get("crno", "")) in allowed_crnos)
        if page * 10000 >= total_count or not page_rows:
            break
        page += 1
    return rows


def _fetch_summary_for_companies(
    client: HttpClient,
    data_key: str,
    year: int,
    crnos: list[str],
) -> list[dict]:
    rows: list[dict] = []
    for crno in crnos:
        page_rows, _ = _fetch_summary_page(
            client, data_key, year=year, page=1, crno=crno
        )
        rows.extend(page_rows)
    return rows


def _normalize_summary(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=SUMMARY_COLUMNS)
    for column in SUMMARY_COLUMNS:
        if column not in frame.columns:
            frame[column] = ""
        frame[column] = frame[column].fillna("").astype(str)
    return frame[SUMMARY_COLUMNS].drop_duplicates(
        ["crno", "bizYear", "basDt", "fnclDcd"], keep="last"
    )


def _fetch_summaries(
    *,
    client: HttpClient,
    data_key: str,
    corp_map: pd.DataFrame,
    start_year: int,
    end_year: int,
    small_universe_threshold: int,
) -> pd.DataFrame:
    crnos = sorted({str(value) for value in corp_map["jurir_no"] if str(value).strip()})
    allowed = set(crnos)
    rows: list[dict] = []
    use_company_queries = len(crnos) <= max(int(small_universe_threshold), 0)
    for year in range(start_year, end_year + 1):
        if use_company_queries:
            fetched = _fetch_summary_for_companies(client, data_key, year, crnos)
        else:
            fetched = _fetch_summary_for_year(client, data_key, year, allowed)
        rows.extend(fetched)
        print(f"data.go.kr financial progress: {year} rows={len(fetched)}")
    return _normalize_summary(pd.DataFrame(rows))


def _fetch_company_profile(
    client: HttpClient,
    data_key: str,
    *,
    stock_code: str,
    corp_code: str,
    crno: str,
    query_bas_dt: str,
    fetched_at: str,
) -> list[dict]:
    rows: list[dict] = []
    page = 1
    while True:
        params = {
            "serviceKey": data_key,
            "resultType": "json",
            "pageNo": page,
            "numOfRows": 100,
            "crno": crno,
            "basDt": query_bas_dt,
        }
        page_rows, total_count = _data_go_items(
            client.get_json(DATA_GO_COMPANY_PROFILE_URL, params)
        )
        for source_row in page_rows:
            rows.append(
                {
                    "stock_code": stock_code,
                    "corp_code": corp_code,
                    "query_bas_dt": query_bas_dt,
                    "fetched_at": fetched_at,
                    **source_row,
                }
            )
        if page * 100 >= total_count or not page_rows:
            break
        page += 1
    return rows


def _normalize_company_profiles(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=COMPANY_PROFILE_COLUMNS)
    normalized = frame.copy()
    for column in COMPANY_PROFILE_COLUMNS:
        if column not in normalized.columns:
            normalized[column] = ""
        normalized[column] = normalized[column].fillna("").astype(str).str.strip()
    normalized["stock_code"] = normalized["stock_code"].map(_normalize_code)
    normalized = normalized[
        normalized["stock_code"].astype(bool) & normalized["crno"].astype(bool)
    ]
    return (
        normalized[COMPANY_PROFILE_COLUMNS]
        .drop_duplicates(["crno", "fstOpegDt", "lastOpegDt"], keep="last")
        .sort_values(["stock_code", "fstOpegDt", "lastOpegDt"])
        .reset_index(drop=True)
    )


def _fetch_company_profiles(
    *,
    client: HttpClient,
    data_key: str,
    corp_map: pd.DataFrame,
    existing: pd.DataFrame,
    query_bas_dt: str,
    refresh: bool,
    checkpoint_path: Path,
    checkpoint_every: int,
) -> pd.DataFrame:
    profiles = _normalize_company_profiles(existing)
    completed_crnos = (
        set(profiles["crno"].astype(str)) - {""} if not refresh else set()
    )
    candidates = corp_map.copy()
    candidates["stock_code"] = candidates["stock_code"].map(_normalize_code)
    candidates["jurir_no"] = candidates["jurir_no"].fillna("").astype(str).str.strip()
    candidates = candidates[
        candidates["jurir_no"].astype(bool)
        & ~candidates["jurir_no"].isin(completed_crnos)
    ].drop_duplicates("jurir_no", keep="last")

    fetched_parts: list[pd.DataFrame] = []
    failures: dict[str, str] = {}
    fetched_at = datetime.now().isoformat(timespec="seconds")

    def save_checkpoint() -> pd.DataFrame:
        fetched = _normalize_company_profiles(
            pd.concat(fetched_parts, ignore_index=True)
            if fetched_parts
            else pd.DataFrame()
        )
        merged = _normalize_company_profiles(
            _merge_by_key(
                profiles,
                fetched,
                ["crno", "fstOpegDt", "lastOpegDt"],
            )
        )
        if not merged.empty:
            checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            merged.to_parquet(checkpoint_path, index=False)
        return merged

    total = len(candidates)
    for completed, row in enumerate(candidates.to_dict("records"), start=1):
        stock_code = _normalize_code(row["stock_code"])
        crno = str(row["jurir_no"]).strip()
        try:
            rows = _fetch_company_profile(
                client,
                data_key,
                stock_code=stock_code,
                corp_code=str(row["corp_code"]).strip(),
                crno=crno,
                query_bas_dt=query_bas_dt,
                fetched_at=fetched_at,
            )
            if rows:
                fetched_parts.append(pd.DataFrame(rows))
        except Exception as exc:
            failures[stock_code] = f"{type(exc).__name__}: {exc}"
        if completed % max(int(checkpoint_every), 1) == 0:
            save_checkpoint()
        if completed % 100 == 0 or completed == total:
            print(f"data.go.kr company profile progress: {completed}/{total}")

    merged = save_checkpoint()
    if failures:
        examples = dict(list(sorted(failures.items()))[:10])
        raise RuntimeError(
            f"data.go.kr company profile lookup failed for {len(failures)} codes; "
            f"checkpoint saved, rerun the same command. examples={examples}"
        )
    return merged


def _latest_non_empty_row(group: pd.DataFrame, column: str) -> pd.Series | None:
    selected = group[group[column].astype(str).str.strip().ne("")]
    if selected.empty:
        return None
    return selected.iloc[-1]


def _build_industry_map(
    profiles: pd.DataFrame,
    corp_map: pd.DataFrame,
) -> pd.DataFrame:
    profiles = _normalize_company_profiles(profiles)
    if profiles.empty:
        return pd.DataFrame(columns=INDUSTRY_MAP_COLUMNS)

    mapping = corp_map.copy()
    mapping["stock_code"] = mapping["stock_code"].map(_normalize_code)
    mapping["jurir_no"] = mapping["jurir_no"].fillna("").astype(str).str.strip()
    mapping = mapping.drop_duplicates("jurir_no", keep="last")
    mapped_names = {
        str(row["jurir_no"]): {
            "stock_code": _normalize_code(row["stock_code"]),
            "corp_code": str(row["corp_code"]).strip(),
            "corp_name": str(row.get("corp_name", "")).strip(),
        }
        for row in mapping.to_dict("records")
        if str(row["jurir_no"]).strip()
    }

    rows: list[dict] = []
    for crno, group in profiles.groupby("crno", sort=True):
        group = group.sort_values(
            ["fstOpegDt", "lastOpegDt", "query_bas_dt", "fetched_at"]
        )
        industry = _latest_non_empty_row(group, "sicNm")
        main_business = _latest_non_empty_row(group, "enpMainBizNm")
        latest = group.iloc[-1]
        identity = mapped_names.get(str(crno), {})
        rows.append(
            {
                "stock_code": identity.get("stock_code", latest["stock_code"]),
                "corp_code": identity.get("corp_code", latest["corp_code"]),
                "crno": str(crno),
                "corp_name": (
                    str(latest["corpNm"]).strip()
                    or str(identity.get("corp_name", "")).strip()
                ),
                "listed_name": str(latest["enpPbanCmpyNm"]).strip(),
                "industry_name": "" if industry is None else industry["sicNm"],
                "industry_first_observed_date": (
                    "" if industry is None else industry["fstOpegDt"]
                ),
                "industry_last_observed_date": (
                    "" if industry is None else industry["lastOpegDt"]
                ),
                "main_business_name": (
                    "" if main_business is None else main_business["enpMainBizNm"]
                ),
                "main_business_first_observed_date": (
                    "" if main_business is None else main_business["fstOpegDt"]
                ),
                "main_business_last_observed_date": (
                    "" if main_business is None else main_business["lastOpegDt"]
                ),
                "market_name": str(latest["corpRegMrktDcdNm"]).strip(),
                "employee_count": str(latest["enpEmpeCnt"]).strip(),
                "establishment_date": str(latest["enpEstbDt"]).strip(),
                "source_query_date": str(latest["query_bas_dt"]).strip(),
                "fetched_at": str(latest["fetched_at"]).strip(),
            }
        )
    return (
        pd.DataFrame(rows, columns=INDUSTRY_MAP_COLUMNS)
        .sort_values("stock_code")
        .reset_index(drop=True)
    )


def _write_report(
    *,
    raw_dir: Path,
    start_year: int,
    end_year: int,
    candidate_codes: set[str],
    excluded_codes: set[str],
    corp_map: pd.DataFrame,
    disclosures: pd.DataFrame,
    summary: pd.DataFrame,
    company_profiles: pd.DataFrame,
    industry_map: pd.DataFrame,
    dart_request_count: int,
    data_go_request_count: int,
) -> None:
    mapped_crnos = set(corp_map["jurir_no"].astype(str)) - {""}
    report_path = raw_dir / REPORT_FILE
    now = datetime.now().isoformat(timespec="seconds")
    # This report replaces the old one; keep the other sources' refresh times.
    previous = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
    financial_crnos = set(summary["crno"].astype(str)) - {""}
    report = {
        "created_at": now,
        SOURCE_REFRESH_KEY: dict(previous.get(SOURCE_REFRESH_KEY) or {}),
        "start_year": start_year,
        "end_year": end_year,
        "candidate_codes": len(candidate_codes),
        "common_share_codes": int(len(corp_map)),
        "non_common_or_unmapped_codes": len(excluded_codes),
        "non_common_or_unmapped_examples": sorted(excluded_codes)[:30],
        "corp_map_with_jurir_no": int(corp_map["jurir_no"].astype(bool).sum()),
        "disclosure_rows": int(len(disclosures)),
        "disclosure_companies": int(disclosures["corp_code"].nunique()) if not disclosures.empty else 0,
        "financial_rows": int(len(summary)),
        "financial_crnos": len(financial_crnos),
        "financial_company_coverage": (
            len(mapped_crnos & financial_crnos) / len(mapped_crnos) if mapped_crnos else 0.0
        ),
        "company_profile_rows": int(len(company_profiles)),
        "company_profile_crnos": (
            int(company_profiles["crno"].nunique()) if not company_profiles.empty else 0
        ),
        "industry_map_rows": int(len(industry_map)),
        "industry_name_rows": (
            int(industry_map["industry_name"].astype(bool).sum())
            if not industry_map.empty
            else 0
        ),
        "api_requests": {
            "opendart": int(dart_request_count),
            "data_go_kr": int(data_go_request_count),
        },
        "outputs": {
            "dart_corp_codes": str(raw_dir / DART_CORP_CODES_FILE),
            "corp_map": str(raw_dir / CORP_MAP_FILE),
            "disclosures": str(raw_dir / DISCLOSURE_FILE),
            "summary": str(raw_dir / SUMMARY_FILE),
            "company_profiles": str(raw_dir / COMPANY_PROFILE_FILE),
            "industry_map": str(raw_dir / INDUSTRY_MAP_FILE),
        },
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def _dart_client(args: argparse.Namespace, max_requests: int) -> HttpClient:
    return HttpClient(
        timeout=args.timeout_seconds,
        retries=args.request_retries,
        sleep_seconds=args.request_sleep_seconds,
        max_requests_per_minute=args.dart_max_requests_per_minute,
        max_requests=max_requests,
        service_name="OpenDART",
    )


def _data_go_client(args: argparse.Namespace) -> HttpClient:
    return HttpClient(
        timeout=args.timeout_seconds,
        retries=args.request_retries,
        sleep_seconds=args.request_sleep_seconds,
        max_requests_per_minute=args.data_go_max_requests_per_minute,
        max_requests=args.data_go_max_requests_per_run,
        service_name="data.go.kr",
    )


def _print_limits(service: str, per_minute: float, per_run: int) -> None:
    print(f"{service} limits: {per_minute:g}/minute, {per_run}/run")


def _update_quarterly(
    args: argparse.Namespace, raw_dir: Path, dart_key: str, corp_map: pd.DataFrame, disclosures: pd.DataFrame
) -> tuple[dict, int]:
    """Quarterly values and their request count."""
    clients = [
        _dart_client(args, limit) for limit in (args.dart_max_requests_per_run, args.xbrl_max_requests_per_run)
    ]
    stats = _update_quarterly_values(
        client=clients[0],
        xbrl_client=clients[1],
        dart_key=dart_key,
        raw_dir=raw_dir,
        corp_map=corp_map,
        disclosures=disclosures,
        start_year=int(args.quarterly_start_year),
        end_year=_quarterly_end_year(args),
        refresh_years=args.quarterly_refresh_years,
        workers=args.max_workers,
        checkpoint_every=args.checkpoint_every,
        reparse=args.reparse_xbrl,
    )
    return stats, clients[0].request_count + clients[1].request_count


def _update_annual_xbrl(
    args: argparse.Namespace,
    raw_dir: Path,
    dart_key: str,
    corp_map: pd.DataFrame,
    disclosures: pd.DataFrame,
    summary: pd.DataFrame,
) -> tuple[dict[str, object], int]:
    """Values of every annual filing version and their request count."""
    client = _dart_client(args, args.xbrl_max_requests_per_run)
    stats = _update_xbrl_versions(
        client=client,
        dart_key=dart_key,
        raw_dir=raw_dir,
        corp_map=corp_map,
        disclosures=disclosures,
        summary=summary,
        workers=args.max_workers,
        checkpoint_every=args.checkpoint_every,
        reparse=args.reparse_xbrl,
    )
    return stats, client.request_count


def _update_stock_issuance(
    args: argparse.Namespace, raw_dir: Path, client: HttpClient, data_key: str
) -> tuple[dict, int]:
    """Download the issued-share disclosures. Returns the statistics and the request count."""
    count_before = client.request_count
    start_year, end_year = _stock_issuance_years(args)
    stock_issuance, expected_counts = _fetch_stock_issuance_disclosures(
        client=client, data_key=data_key, start_year=start_year, end_year=end_year
    )
    path = raw_dir / STOCK_ISSUANCE_FILE
    _atomic_write_parquet(stock_issuance, path)
    _record_source_time(raw_dir, "stock_issuance")
    stats = _stock_issuance_stats(stock_issuance, expected_year_counts=expected_counts)
    print(f"saved: {path} rows={len(stock_issuance)}")
    return stats, client.request_count - count_before


def _update_stock_dividends(
    raw_dir: Path, client: HttpClient, data_key: str
) -> tuple[dict[str, object], int, dict[str, int]]:
    """Download the dividends and keep earlier rows the source no longer returns.

    Returns the statistics, the request count and what was retained.
    """
    count_before = client.request_count
    path = raw_dir / STOCK_DIVIDEND_FILE
    stock_dividends, retention = _merge_stock_dividends(
        _read_existing(path), _fetch_stock_dividends(client=client, data_key=data_key)
    )
    _atomic_write_parquet(stock_dividends, path)
    _record_source_time(raw_dir, "stock_dividends")
    print(f"saved: {path} rows={len(stock_dividends)}")
    return _stock_dividend_stats(stock_dividends), client.request_count - count_before, retention


def _refresh_corp_map(
    args: argparse.Namespace, raw_dir: Path, client: HttpClient, dart_key: str, candidate_codes: set[str]
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """(all mapped companies, those among candidate_codes, excluded codes)."""
    path = raw_dir / CORP_MAP_FILE
    existing = _read_existing(path)
    dart_map = _load_or_download_corp_code_map(
        client=client,
        dart_key=dart_key,
        cache_path=raw_dir / DART_CORP_CODES_FILE,
        max_age_days=args.corp_code_cache_max_age_days,
        force_refresh=args.refresh_corp_codes,
    )
    full_corp_map, excluded_codes = _build_corp_map(
        client=client,
        dart_key=dart_key,
        dart_map=dart_map,
        candidate_codes=candidate_codes,
        existing=existing,
        workers=args.max_workers,
        checkpoint_path=path,
        checkpoint_every=args.checkpoint_every,
    )
    full_corp_map.to_parquet(path, index=False)
    corp_map = full_corp_map[full_corp_map["stock_code"].map(_normalize_code).isin(candidate_codes)].copy()
    print(f"saved: {path} rows={len(full_corp_map)} selected_rows={len(corp_map)}")
    return full_corp_map, corp_map, excluded_codes


def _refresh_disclosures(
    args: argparse.Namespace,
    raw_dir: Path,
    client: HttpClient,
    dart_key: str,
    corp_map: pd.DataFrame,
    end_date: pd.Timestamp,
) -> pd.DataFrame:
    """The filing list: full history for new companies, the recent overlap for the others."""
    path = raw_dir / DISCLOSURE_FILE
    existing = _read_existing(path, DISCLOSURE_COLUMNS)
    if args.skip_disclosures:
        return existing
    corp_codes = set(corp_map["corp_code"].astype(str)) - {""}
    known = set(existing["corp_code"].astype(str)) - {""} if not existing.empty else set()
    fetched: list[pd.DataFrame] = []
    if missing := sorted(corp_codes - known):
        fetched.append(
            _fetch_initial_disclosures(
                client=client,
                dart_key=dart_key,
                corp_codes=missing,
                start_date=f"{args.start_year}0101",
                end_date=end_date.strftime("%Y%m%d"),
                workers=args.max_workers,
            )
        )
    if not existing.empty:
        fetch_start = _disclosure_fetch_start(
            existing, corp_codes, start_year=args.start_year, overlap_days=args.disclosure_overlap_days
        )
        print(f"OpenDART disclosure refresh from {fetch_start.date()}")
        if fetch_start <= end_date:
            fetched.append(
                _fetch_recent_disclosures(
                    client=client,
                    dart_key=dart_key,
                    corp_codes=corp_codes,
                    start=fetch_start,
                    end=end_date,
                    workers=args.max_workers,
                )
            )
    normalized = _normalize_disclosures(pd.concat(fetched, ignore_index=True) if fetched else pd.DataFrame())
    disclosures = _merge_by_key(existing, normalized, ["rcept_no"]).sort_values(["rcept_dt", "rcept_no"])
    disclosures.to_parquet(path, index=False)
    _record_source_time(raw_dir, "disclosures")
    print(f"saved: {path} rows={len(disclosures)}")
    return disclosures


def _refresh_summary(
    args: argparse.Namespace, raw_dir: Path, client: HttpClient, data_key: str, corp_map: pd.DataFrame, end_year: int
) -> pd.DataFrame:
    """Annual summary statements of data.go.kr."""
    path = raw_dir / SUMMARY_FILE
    existing = _read_existing(path, SUMMARY_COLUMNS)
    if args.skip_financials:
        return existing
    fetched = _fetch_summaries(
        client=client,
        data_key=data_key,
        corp_map=corp_map,
        start_year=args.start_year,
        end_year=end_year,
        small_universe_threshold=args.small_universe_threshold,
    )
    summary = _merge_by_key(existing, fetched, ["crno", "bizYear", "basDt", "fnclDcd"]).sort_values(
        ["bizYear", "crno", "fnclDcd"]
    )
    summary.to_parquet(path, index=False)
    _record_source_time(raw_dir, "summary")
    print(f"saved: {path} rows={len(summary)}")
    return summary


def _refresh_industry_map(
    args: argparse.Namespace,
    raw_dir: Path,
    client: HttpClient,
    data_key: str,
    corp_map: pd.DataFrame,
    end_date: pd.Timestamp,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(company profiles, industry map)."""
    path = raw_dir / COMPANY_PROFILE_FILE
    profiles = _read_existing(path, COMPANY_PROFILE_COLUMNS)
    if args.include_company_profiles:
        profiles = _fetch_company_profiles(
            client=client,
            data_key=data_key,
            corp_map=corp_map,
            existing=profiles,
            query_bas_dt=end_date.strftime("%Y%m%d"),
            refresh=args.refresh_company_profiles,
            checkpoint_path=path,
            checkpoint_every=args.checkpoint_every,
        )
        profiles.to_parquet(path, index=False)
        print(f"saved: {path} rows={len(profiles)}")
    industry_map = _build_industry_map(profiles, corp_map)
    if not industry_map.empty:
        industry_map.to_parquet(raw_dir / INDUSTRY_MAP_FILE, index=False)
        print(
            f"saved: {raw_dir / INDUSTRY_MAP_FILE} rows={len(industry_map)} "
            f"with_industry={industry_map['industry_name'].astype(bool).sum()}"
        )
    return profiles, industry_map


def _run_xbrl_linkbases_only(args: argparse.Namespace, raw_dir: Path) -> int:
    client = _dart_client(args, args.xbrl_max_requests_per_run)
    stats = _update_xbrl_linkbases(
        client=client, dart_key=_required_env("OPENDART_API_KEY"), raw_dir=raw_dir, workers=args.max_workers
    )
    print(f"xbrl_linkbases: api_requests={client.request_count}")
    return 0 if not stats["fetched_failed"] else 1


def _run_quarterly_only(args: argparse.Namespace, raw_dir: Path) -> int:
    stats, requests = _update_quarterly(
        args,
        raw_dir,
        _required_env("OPENDART_API_KEY"),
        _read_existing(_required_raw(raw_dir / CORP_MAP_FILE)),
        _read_existing(_required_raw(raw_dir / DISCLOSURE_FILE), DISCLOSURE_COLUMNS),
    )
    _update_quarterly_report(raw_dir=raw_dir, stats=stats, request_count=requests)
    print(f"saved: {raw_dir / REPORT_FILE}")
    return 0


def _run_company_industry_only(args: argparse.Namespace, raw_dir: Path) -> int:
    client = _dart_client(args, args.dart_max_requests_per_run)
    stats = _update_company_industry(
        client=client,
        dart_key=_required_env("OPENDART_API_KEY"),
        raw_dir=raw_dir,
        workers=args.max_workers,
        checkpoint_every=args.checkpoint_every,
    )
    print(f"company_industry: {stats} api_requests={client.request_count}")
    return 0


def _run_xbrl_versions_only(args: argparse.Namespace, raw_dir: Path) -> int:
    dart_key = _required_env("OPENDART_API_KEY")
    _print_limits("OpenDART XBRL", args.dart_max_requests_per_minute, args.xbrl_max_requests_per_run)
    stats, requests = _update_annual_xbrl(
        args,
        raw_dir,
        dart_key,
        _read_existing(_required_raw(raw_dir / CORP_MAP_FILE)),
        _read_existing(_required_raw(raw_dir / DISCLOSURE_FILE), DISCLOSURE_COLUMNS),
        _read_existing(_required_raw(raw_dir / SUMMARY_FILE), SUMMARY_COLUMNS),
    )
    _update_xbrl_report(raw_dir=raw_dir, stats=stats, request_count=requests)
    print(f"saved: {raw_dir / REPORT_FILE}")
    return 0


def _run_stock_issuance_only(args: argparse.Namespace, raw_dir: Path) -> int:
    data_key = _required_env("DATA_GO_KR_SERVICE_KEY")
    client = _data_go_client(args)
    _print_limits("data.go.kr API", args.data_go_max_requests_per_minute, args.data_go_max_requests_per_run)
    stats, requests = _update_stock_issuance(args, raw_dir, client, data_key)
    _update_stock_issuance_report(raw_dir=raw_dir, stats=stats, request_count=requests)
    print(f"saved: {raw_dir / REPORT_FILE}")
    print("stock_issuance:", stats)
    return 0


def _run_dividends_only(args: argparse.Namespace, raw_dir: Path) -> int:
    data_key = _required_env("DATA_GO_KR_SERVICE_KEY")
    client = _data_go_client(args)
    _print_limits("data.go.kr API", args.data_go_max_requests_per_minute, args.data_go_max_requests_per_run)
    stats, requests, retention = _update_stock_dividends(raw_dir, client, data_key)
    _update_stock_dividend_report(raw_dir=raw_dir, stats=stats, request_count=requests, retention=retention)
    print("stock_dividends retained from earlier:", retention)
    print(f"saved: {raw_dir / REPORT_FILE}")
    print("stock_dividends:", stats)
    return 0


def _priority_codes(value: str) -> set[str]:
    if not value.strip():
        return set()
    path = Path(value)
    items = path.read_text(encoding="utf-8").split() if path.exists() else value.split(",")
    return {_normalize_code(item) for item in items if item.strip()}


def _update_dart_share_counts(args: argparse.Namespace, raw_dir: Path, dart_key: str) -> dict[str, object]:
    """Fetch share counts of periodic reports not yet requested (or corrected since), up to the
    per-run cap. Rows of earlier receipts are kept: each was the version known before its correction."""
    targets = share_count_targets(
        _read_existing(_required_raw(raw_dir / QUARTERLY_VALUES_FILE)),
        _read_existing(_required_raw(raw_dir / DISCLOSURE_FILE), DISCLOSURE_COLUMNS),
    )
    status_path, rows_path = raw_dir / SHARE_COUNT_STATUS_FILE, raw_dir / SHARE_COUNT_FILE
    status = _read_existing(status_path, SHARE_COUNT_STATUS_COLUMNS)
    todo = requests_to_make(targets, status, _priority_codes(args.share_count_priority_codes))
    client = _dart_client(args, args.share_count_max_requests)
    new_status: list[dict] = []
    new_rows: list[pd.DataFrame] = []
    stopped = ""

    def save() -> None:
        keys = ["corp_code", "bsns_year", "reprt_code"]
        merged = pd.concat([status, pd.DataFrame(new_status, columns=SHARE_COUNT_STATUS_COLUMNS)], ignore_index=True)
        _atomic_write_parquet(merged.drop_duplicates(keys, keep="last").reset_index(drop=True), status_path)
        if new_rows:
            # Read the stored rows again: the report-body mode writes the same file.
            stored = pd.concat([_read_existing(rows_path), *new_rows], ignore_index=True)
            stored = stored.drop_duplicates(["rcptNo", "dataSno", "stckIssuTcntClsfNm", "stacDt", "source"], keep="last")
            _atomic_write_parquet(stored.reset_index(drop=True), rows_path)

    for number, target in enumerate(todo.itertuples(index=False), start=1):
        if client.request_count >= args.share_count_max_requests:
            stopped = "per-run cap"
            break
        params = {"corp_code": target.corp_code, "bsns_year": target.bsns_year, "reprt_code": target.reprt_code}
        try:
            payload = client.get_json(SHARE_COUNT_URL, {"crtfc_key": dart_key, **params})
        except (RuntimeError, OSError) as exc:  # OSError: URLError/timeout after the retries
            stopped = f"request error: {str(exc)[:200]}"
            break
        code = str(payload.get("status", ""))
        if code == "020":
            stopped = "OpenDART daily limit (status 020)"
            break
        if code not in {"000", "013"}:
            # Key, permission or maintenance errors are not answers about this report: stop and
            # leave the target unrecorded so the next run asks again.
            stopped = f"OpenDART status {code}: {str(payload.get('message', ''))[:200]}"
            break
        items = (payload.get("list") or []) if code == "000" else []
        result = "ok" if items else "no_data"
        frame = normalize_share_rows(items, stock_code=target.stock_code, bsns_year=target.bsns_year,
                                     reprt_code=target.reprt_code)
        if not frame.empty:
            new_rows.append(frame)
        new_status.append({**params, "status": result, "rcept_no": frame["rcptNo"].max() if not frame.empty else "",
                           "latest_rcept_no": target.latest_rcept_no,
                           "fetched_at": datetime.now().isoformat(timespec="seconds")})
        if number % max(int(args.checkpoint_every), 1) == 0:
            save()
    save()
    done = pd.DataFrame(new_status, columns=SHARE_COUNT_STATUS_COLUMNS)
    return {
        "targets": int(len(targets)),
        "to_do_before_run": int(len(todo)),
        "requested": int(len(done)),
        "status": {str(k): int(v) for k, v in done["status"].value_counts().items()},
        "left": int(len(todo) - len(done)),
        "stopped": stopped,
        "api_requests": client.request_count,
    }


def _document_text(payload: bytes) -> str:
    """All XML files of a document.xml zip, decoded (bodies are EUC-KR, some UTF-8)."""
    parts = []
    with ZipFile(BytesIO(payload)) as archive:
        for name in archive.namelist():
            raw = archive.read(name)
            for encoding in ("utf-8", "euc-kr", "cp949"):
                try:
                    parts.append(raw.decode(encoding))
                    break
                except UnicodeDecodeError:
                    continue
    return "\n".join(parts)


def _update_share_count_documents(args: argparse.Namespace, raw_dir: Path, dart_key: str) -> dict[str, object]:
    """Parse the share table of report bodies the structured table does not cover, up to the cap."""
    disclosures = _read_existing(_required_raw(raw_dir / DISCLOSURE_FILE), DISCLOSURE_COLUMNS)
    versions = pd.concat([annual_filing_versions(disclosures), quarter_filing_versions(disclosures)], ignore_index=True)
    corp_stock = dict(zip(disclosures["corp_code"], disclosures["stock_code"]))
    rows_path, status_path = raw_dir / SHARE_COUNT_FILE, raw_dir / DOCUMENT_STATUS_FILE
    rows = _read_existing(_required_raw(rows_path))
    targets = document_targets(versions, rows, _read_existing(raw_dir / SHARE_COUNT_STATUS_FILE,
                                                             SHARE_COUNT_STATUS_COLUMNS), corp_stock)
    status = _read_existing(status_path, DOCUMENT_STATUS_COLUMNS)
    todo = targets[~targets["rcept_no"].isin(set(status["rcept_no"]))]
    priority = _priority_codes(args.share_count_priority_codes)
    todo = todo.assign(_first=todo["stock_code"].isin(priority)).sort_values(
        ["_first", "rcept_no"], ascending=[False, False]).drop(columns="_first")
    client = _dart_client(args, args.share_count_document_max_requests)
    new_status: list[dict] = []
    new_rows: list[pd.DataFrame] = []
    stopped = ""

    def save() -> None:
        merged = pd.concat([status, pd.DataFrame(new_status, columns=DOCUMENT_STATUS_COLUMNS)], ignore_index=True)
        _atomic_write_parquet(merged.drop_duplicates("rcept_no", keep="last").reset_index(drop=True), status_path)
        if new_rows:
            stored = pd.concat([_read_existing(rows_path), *new_rows], ignore_index=True)
            stored = stored.drop_duplicates(["rcptNo", "dataSno", "stckIssuTcntClsfNm", "stacDt", "source"], keep="last")
            _atomic_write_parquet(stored.reset_index(drop=True), rows_path)

    for number, target in enumerate(todo.itertuples(index=False), start=1):
        if client.request_count >= args.share_count_document_max_requests:
            stopped = "per-run cap"
            break
        try:
            payload = client.get_bytes(DOCUMENT_URL, {"crtfc_key": dart_key, "rcept_no": target.rcept_no})
        except (RuntimeError, OSError) as exc:  # OSError: URLError/timeout after the retries
            stopped = f"request error: {str(exc)[:200]}"
            break
        if payload[:2] != b"PK":
            code = _dart_payload_status(payload)  # JSON or XML status reply
            if code in {"013", "014"}:  # no such document: a lasting answer
                new_status.append({"rcept_no": target.rcept_no, "status": "no_document", "classes": "",
                                   "fetched_at": datetime.now().isoformat(timespec="seconds")})
                continue
            stopped = ("OpenDART daily limit (status 020)" if code == "020"
                       else f"OpenDART status {code or 'unknown'}")
            break
        try:
            text = _document_text(payload)
        except Exception:  # noqa: BLE001 - a broken archive is left unrecorded and asked again next run
            continue
        frame = document_share_rows(text, rcept_no=target.rcept_no, corp_code=target.corp_code,
                                    stock_code=target.stock_code, bsns_year=target.bsns_year,
                                    reprt_code=target.reprt_code, statement_date=target.statement_date)
        if not frame.empty:
            new_rows.append(frame)
        new_status.append({"rcept_no": target.rcept_no, "status": "ok" if not frame.empty else "no_table",
                           "classes": ",".join(frame["stckIssuTcntClsfNm"]),
                           "fetched_at": datetime.now().isoformat(timespec="seconds")})
        if number % max(int(args.checkpoint_every), 1) == 0:
            save()
    save()
    done = pd.DataFrame(new_status, columns=DOCUMENT_STATUS_COLUMNS)
    return {
        "targets": int(len(targets)),
        "to_do_before_run": int(len(todo)),
        "requested": int(len(done)),
        "status": {str(k): int(v) for k, v in done["status"].value_counts().items()},
        "left": int(len(todo) - len(done)),
        "stopped": stopped,
        "api_requests": client.request_count,
    }


def _run_share_count_documents_only(args: argparse.Namespace, raw_dir: Path) -> int:
    _print_limits("OpenDART documents", args.dart_max_requests_per_minute, args.share_count_document_max_requests)
    stats = _update_share_count_documents(args, raw_dir, _required_env("OPENDART_API_KEY"))
    print("share_count_documents:", stats)
    return 0


def _run_share_counts_only(args: argparse.Namespace, raw_dir: Path) -> int:
    _print_limits("OpenDART share counts", args.dart_max_requests_per_minute, args.share_count_max_requests)
    stats = _update_dart_share_counts(args, raw_dir, _required_env("OPENDART_API_KEY"))
    print("share_counts:", stats)
    return 0


# Option that refreshes one source and nothing else -> what it runs.
ONLY_MODES = {
    "share_counts_only": _run_share_counts_only,
    "share_count_documents_only": _run_share_count_documents_only,
    "stock_issuance_only": _run_stock_issuance_only,
    "dividends_only": _run_dividends_only,
    "xbrl_versions_only": _run_xbrl_versions_only,
    "company_industry_only": _run_company_industry_only,
    "quarterly_only": _run_quarterly_only,
    "xbrl_linkbases_only": _run_xbrl_linkbases_only,
}


def _quarterly_end_year(args: argparse.Namespace) -> int:
    return int(args.quarterly_end_year or pd.Timestamp.today().year)


def _stock_issuance_years(args: argparse.Namespace) -> tuple[int, int]:
    return int(args.stock_issuance_start_year), int(args.stock_issuance_end_year or pd.Timestamp.today().year)


def _selected_mode(args: argparse.Namespace) -> str | None:
    """Check the options that depend on each other; return the chosen --...-only option."""
    chosen = [name for name in ONLY_MODES if getattr(args, name)]
    if len(chosen) > 1:
        options = [f"--{name.replace('_', '-')}" for name in ONLY_MODES]
        raise ValueError(f"{', '.join(options[:-1])} and {options[-1]} cannot be used together")
    if (args.include_quarterly or args.quarterly_only) and not (
        QUARTERLY_START_YEAR <= int(args.quarterly_start_year) <= _quarterly_end_year(args)
    ):
        raise ValueError(
            f"Quarterly years must satisfy {QUARTERLY_START_YEAR} <= "
            "quarterly-start-year <= quarterly-end-year"
        )
    if args.include_stock_issuance or args.stock_issuance_only:
        start_year, end_year = _stock_issuance_years(args)
        if start_year < 2015 or end_year < start_year:
            raise ValueError(
                "Stock-issuance years must satisfy "
                "2015 <= stock-issuance-start-year <= stock-issuance-end-year"
            )
    return chosen[0] if chosen else None


def main() -> int:
    args = parse_args()
    _load_env()
    raw_dir = _resolve(args.raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    if mode := _selected_mode(args):
        return ONLY_MODES[mode](args, raw_dir)
    return _run_all_sources(args, raw_dir)


def _run_all_sources(args: argparse.Namespace, raw_dir: Path) -> int:
    dart_key = _required_env("OPENDART_API_KEY")
    data_key = _required_env("DATA_GO_KR_SERVICE_KEY")
    close_file = _resolve(args.close_file)
    end_year = int(args.end_year or (pd.Timestamp.today().year - 1))
    if args.start_year < 2015 or end_year < args.start_year:
        raise ValueError("Financial years must satisfy 2015 <= start-year <= end-year")
    end_date = pd.Timestamp(args.end_date or pd.Timestamp.today()).normalize()
    candidate_codes = _load_candidate_codes(close_file, _parse_codes(args.codes))
    dart_client = _dart_client(args, args.dart_max_requests_per_run)
    data_go_client = _data_go_client(args)
    _print_limits("OpenDART API", args.dart_max_requests_per_minute, args.dart_max_requests_per_run)
    _print_limits("data.go.kr API", args.data_go_max_requests_per_minute, args.data_go_max_requests_per_run)

    # Sources that are not refreshed keep their earlier file and are still reported.
    issuance_stats: dict | None = None
    issuance_requests = 0
    if args.include_stock_issuance:
        issuance_stats, issuance_requests = _update_stock_issuance(args, raw_dir, data_go_client, data_key)
    elif not (stock_issuance := _read_existing(raw_dir / STOCK_ISSUANCE_FILE)).empty:
        issuance_stats = _stock_issuance_stats(stock_issuance)
    dividend_stats: dict[str, object] | None = None
    dividend_requests = 0
    dividend_retention: dict[str, int] | None = None
    if args.include_dividends:
        dividend_stats, dividend_requests, dividend_retention = _update_stock_dividends(
            raw_dir, data_go_client, data_key)
    elif not (stock_dividends := _read_existing(raw_dir / STOCK_DIVIDEND_FILE)).empty:
        dividend_stats = _stock_dividend_stats(stock_dividends)

    full_corp_map, corp_map, excluded_codes = _refresh_corp_map(args, raw_dir, dart_client, dart_key, candidate_codes)
    disclosures = _refresh_disclosures(args, raw_dir, dart_client, dart_key, corp_map, end_date)
    summary = _refresh_summary(args, raw_dir, data_go_client, data_key, corp_map, end_year)
    xbrl_stats: dict[str, object] | None = None
    if args.include_xbrl_versions:
        xbrl_stats, xbrl_requests = _update_annual_xbrl(args, raw_dir, dart_key, full_corp_map, disclosures, summary)
    quarterly_stats: dict[str, object] | None = None
    if args.include_quarterly:
        quarterly_stats, quarterly_requests = _update_quarterly(args, raw_dir, dart_key, full_corp_map, disclosures)
    company_profiles, industry_map = _refresh_industry_map(args, raw_dir, data_go_client, data_key, corp_map, end_date)

    _write_report(
        raw_dir=raw_dir,
        start_year=args.start_year,
        end_year=end_year,
        candidate_codes=candidate_codes,
        excluded_codes=excluded_codes,
        corp_map=corp_map,
        disclosures=disclosures,
        summary=summary,
        company_profiles=company_profiles,
        industry_map=industry_map,
        dart_request_count=dart_client.request_count,
        data_go_request_count=data_go_client.request_count,
    )
    if issuance_stats is not None:
        _update_stock_issuance_report(raw_dir=raw_dir, stats=issuance_stats, request_count=issuance_requests)
    if dividend_stats is not None:
        _update_stock_dividend_report(
            raw_dir=raw_dir, stats=dividend_stats, request_count=dividend_requests, retention=dividend_retention)
    if xbrl_stats is not None:
        _update_xbrl_report(raw_dir=raw_dir, stats=xbrl_stats, request_count=xbrl_requests)
    if quarterly_stats is not None:
        _update_quarterly_report(raw_dir=raw_dir, stats=quarterly_stats, request_count=quarterly_requests)
    print(f"saved: {raw_dir / REPORT_FILE}")
    print(
        "coverage:",
        {
            "candidate_codes": len(candidate_codes),
            "common_share_codes": len(corp_map),
            "excluded_codes": len(excluded_codes),
            "financial_companies": summary["crno"].nunique() if not summary.empty else 0,
            "industry_companies": (
                industry_map["industry_name"].astype(bool).sum()
                if not industry_map.empty
                else 0
            ),
            "opendart_requests": dart_client.request_count,
            "data_go_requests": data_go_client.request_count,
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
