"""OpenDART periodic-report helpers: filing versions and XBRL instance parsing.

Annual reports feed the annual fundamentals; quarterly and half-year reports feed the
quarterly values file (update_kr_stock_fundamentals.py --include-quarterly).

Used by update_kr_stock_fundamentals.py (download) and
build_kr_stock_fundamental_cache.py (versioned point-in-time events).
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from io import BytesIO
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

import numpy as np
import pandas as pd

ANNUAL_REPORT_TOKEN = "사업보고서"
ANNUAL_REPORT_PATTERN = re.compile(
    rf"{ANNUAL_REPORT_TOKEN}\s*\((\d{{4}})[.\-](\d{{2}})\)"
)
ANNUAL_REPORT_CODE = "11011"

# Quarterly and half-year reports. Which quarter a 분기보고서 covers depends on the
# company's fiscal year end, so the report code comes from the values (fnlttMultiAcnt).
QUARTER_REPORT_TOKENS = ("분기보고서", "반기보고서")
QUARTER_REPORT_PATTERN = re.compile(r"(분기보고서|반기보고서)\s*\((\d{4})[.\-](\d{2})\)")
Q1_REPORT_CODE = "11013"
HALF_REPORT_CODE = "11012"
Q3_REPORT_CODE = "11014"
PERIODIC_REPORT_CODES = (Q1_REPORT_CODE, HALF_REPORT_CODE, Q3_REPORT_CODE, ANNUAL_REPORT_CODE)

XBRL_INSTANCE_NS = "http://www.xbrl.org/2003/instance"
XBRL_DIMENSION_MEMBER = "{http://xbrl.org/2006/xbrldi}explicitMember"

STATEMENT_MEMBERS = {
    "ConsolidatedMember": "110",
    "SeparateMember": "120",
}

# Output column -> element local names, in priority order.
ITEM_TAGS: dict[str, tuple[str, ...]] = {
    "fundamental_revenue": ("Revenue",),
    "fundamental_operating_profit": (
        "OperatingIncomeLoss",
        "ProfitLossFromOperatingActivities",
    ),
    "fundamental_net_income": ("ProfitLoss",),
    # Same meaning as the data.go.kr summary field iclsPalClcAmt (matched
    # ProfitLossBeforeTax on 60 of 60 checked filings).
    "fundamental_pretax_income": ("ProfitLossBeforeTax",),
    "fundamental_total_assets": ("Assets",),
    "fundamental_total_liabilities": ("Liabilities",),
    "fundamental_total_equity": ("Equity",),
}
# When the total is not tagged, owners + non-controlling interests. The owners
# part is required; a missing non-controlling part counts as zero.
SUM_FALLBACK_TAGS: dict[str, tuple[str, str]] = {
    "fundamental_net_income": (
        "ProfitLossAttributableToOwnersOfParent",
        "ProfitLossAttributableToNoncontrollingInterests",
    ),
}
INSTANT_ITEMS = frozenset(
    {
        "fundamental_total_assets",
        "fundamental_total_liabilities",
        "fundamental_total_equity",
    }
)
XBRL_ITEM_COLUMNS = tuple(ITEM_TAGS)

ANNUAL_DURATION_DAYS = (350, 380)
QUARTER_DURATION_DAYS = (80, 100)
# Fiscal-year-to-date duration by report code (Q1 year-to-date is the quarter itself).
YTD_DURATION_DAYS = {
    Q1_REPORT_CODE: QUARTER_DURATION_DAYS,
    HALF_REPORT_CODE: (170, 195),
    Q3_REPORT_CODE: (260, 285),
    ANNUAL_REPORT_CODE: ANNUAL_DURATION_DAYS,
}
FLOW_ITEM_COLUMNS = tuple(column for column in ITEM_TAGS if column not in INSTANT_ITEMS)


def extract_period_ym(report_name: object) -> str:
    match = ANNUAL_REPORT_PATTERN.search(str(report_name or ""))
    if not match:
        return ""
    return f"{match.group(1)}{match.group(2)}"


def extract_quarter_period(report_name: object) -> tuple[str, str]:
    """(report kind token, period YYYYMM) of a quarterly or half-year report name, or ("", "")."""
    match = QUARTER_REPORT_PATTERN.search(str(report_name or ""))
    if not match:
        return "", ""
    return match.group(1), f"{match.group(2)}{match.group(3)}"


def annual_filing_versions(disclosures: pd.DataFrame) -> pd.DataFrame:
    """All annual-report filings per company and period, oldest first.

    Columns: corp_code, period_ym, rcept_dt, rcept_no, report_nm,
    version (0 = original), is_final.
    """
    return _filing_versions(disclosures, extract_period_ym)


def quarter_filing_versions(disclosures: pd.DataFrame) -> pd.DataFrame:
    """All quarterly and half-year report filings per company and period end, oldest first.

    Same columns as annual_filing_versions; corrections ([기재정정], [첨부정정], ...)
    are later versions of the same period. Extension requests (...제출기한연장신고서)
    are not filings of the report and are skipped.
    """
    return _filing_versions(disclosures, lambda name: extract_quarter_period(name)[1])


def _filing_versions(disclosures: pd.DataFrame, period_of) -> pd.DataFrame:
    required = {"corp_code", "rcept_dt", "rcept_no", "report_nm"}
    missing = required - set(disclosures.columns)
    if missing:
        raise ValueError(f"Disclosure cache is missing columns: {sorted(missing)}")
    selected = disclosures[list(required)].copy()
    for column in required:
        selected[column] = selected[column].fillna("").astype(str).str.strip()
    selected["period_ym"] = selected["report_nm"].map(period_of)
    selected["rcept_dt"] = selected["rcept_dt"].str.replace(r"\D", "", regex=True)
    selected = selected[
        selected["period_ym"].str.len().eq(6)
        & selected["rcept_dt"].str.len().eq(8)
        & selected["corp_code"].astype(bool)
        & selected["rcept_no"].astype(bool)
    ]
    selected = selected.drop_duplicates("rcept_no", keep="last")
    selected = selected.sort_values(
        ["corp_code", "period_ym", "rcept_dt", "rcept_no"], kind="mergesort"
    ).reset_index(drop=True)
    grouped = selected.groupby(["corp_code", "period_ym"], sort=False)
    selected["version"] = grouped.cumcount()
    selected["is_final"] = selected["version"].eq(grouped["rcept_no"].transform("size") - 1)
    return selected[
        ["corp_code", "period_ym", "rcept_dt", "rcept_no", "report_nm", "version", "is_final"]
    ]


def multi_period_year_periods(versions: pd.DataFrame) -> set[tuple[str, str]]:
    """(corp_code, period_ym) of annual-report periods that follow another period of the
    same company ending earlier in the same calendar year.

    Such years belong to REITs with 6- or 3-month fiscal periods or to a fiscal-month
    change. data.go.kr keeps one summary row per year for them, and its items can mix the
    periods (point-in-time items summed), so the summary row is not used (DATA-025).
    Only earlier periods are compared, so later filings never change the result.
    """
    periods = versions[["corp_code", "period_ym"]].drop_duplicates().sort_values(
        ["corp_code", "period_ym"], kind="mergesort"
    )
    order = periods.groupby(["corp_code", periods["period_ym"].str.slice(0, 4)]).cumcount()
    later = periods[order.gt(0)]
    return set(zip(later["corp_code"], later["period_ym"]))


def instance_from_zip(payload: bytes) -> bytes | None:
    """The XBRL instance (*.xbrl) inside an fnlttXbrl zip, or None."""
    try:
        archive = ZipFile(BytesIO(payload))
    except BadZipFile:
        return None
    names = [name for name in archive.namelist() if name.lower().endswith(".xbrl")]
    if len(names) != 1:
        return None
    return archive.read(names[0])


# ------------------------------------------------------------------ linkbases
# The fnlttXbrl zip also holds the filing's linkbases. Three are kept (one small zip per
# filing, original member names): Korean labels (item names, including company codes),
# calculations (which items add up to which) and presentation (which statement shows an
# item).
LINKBASE_KINDS = ("lab", "cal", "pre")
XLINK = "{http://www.w3.org/1999/xlink}"
LINK = "{http://www.xbrl.org/2003/linkbase}"
STANDARD_LABEL_ROLE = "http://www.xbrl.org/2003/role/label"
# DART statement role codes (…role-D<digit>…): the first digit is the statement.
ROLE_SHEETS = {"2": "BS", "3": "IS", "4": "CIS", "5": "CF", "6": "CE"}
SHEET_ORDER = ("BS", "IS", "CIS", "CF", "CE")


def _linkbase_kind(name: str) -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if not base.endswith(".xml"):
        return ""
    # Older packages: lab_<corp>-ko_<date>.xml, cal_ifrs_for_<corp>_<date>.xml, pre_...;
    # newer ones (2023-): entity<corp>_<date>_lab-ko.xml, ..._cal.xml, ..._pre.xml.
    if re.search(r"(^|_)lab[_-]", base) and "-ko" in base:
        return "lab"
    for kind in ("cal", "pre"):
        if re.search(rf"(^{kind}_|_{kind}\.xml$)", base):
            return kind
    return ""


def linkbases_from_zip(payload: bytes) -> bytes | None:
    """A zip of the Korean label, calculation and presentation linkbases of an fnlttXbrl zip
    (original member names), or None when payload is not a zip. A zip without them gives an
    empty zip, so a stored file also records that nothing was there."""
    try:
        archive = ZipFile(BytesIO(payload))
    except BadZipFile:
        return None
    out = BytesIO()
    with ZipFile(out, "w", compression=ZIP_DEFLATED) as kept:
        for name in archive.namelist():
            if _linkbase_kind(name):
                kept.writestr(name, archive.read(name))
    return out.getvalue()


def _linkbase_members(stored: bytes, kind: str) -> list[ET.Element]:
    with ZipFile(BytesIO(stored)) as archive:
        return [ET.fromstring(archive.read(name)) for name in archive.namelist() if _linkbase_kind(name) == kind]


def linkbase_tag(href: str) -> str:
    """Fact tag ("<family>_<name>", as parse_instance_facts writes it) of a linkbase locator
    href "...xsd#<prefix>_<name>"; the 2010 IFRS prefix "ifrs" becomes "ifrs-full"."""
    fragment = str(href or "").rsplit("#", 1)[-1]
    prefix, separator, name = fragment.partition("_")
    if not separator:
        return fragment
    return f"{'ifrs-full' if prefix == 'ifrs' else prefix}_{name}"


def _locators(link: ET.Element) -> dict[str, str]:
    return {
        str(loc.get(f"{XLINK}label")): linkbase_tag(loc.get(f"{XLINK}href", ""))
        for loc in link.iter(f"{LINK}loc")
    }


def parse_linkbase_labels(stored: bytes) -> dict[str, str]:
    """tag -> Korean standard label (another Korean label role when the standard one is missing)."""
    standard: dict[str, str] = {}
    other: dict[str, str] = {}
    for root in _linkbase_members(stored, "lab"):
        for link in root.iter(f"{LINK}labelLink"):
            locators = _locators(link)
            resources: dict[str, list[tuple[str, str]]] = {}
            for label in link.iter(f"{LINK}label"):
                language = label.get("{http://www.w3.org/XML/1998/namespace}lang", "")
                if language and not language.lower().startswith("ko"):
                    continue
                resources.setdefault(str(label.get(f"{XLINK}label")), []).append(
                    (str(label.get(f"{XLINK}role", "")), " ".join((label.text or "").split()))
                )
            for arc in link.iter(f"{LINK}labelArc"):
                tag = locators.get(str(arc.get(f"{XLINK}from")))
                if not tag:
                    continue
                for role, text in resources.get(str(arc.get(f"{XLINK}to")), []):
                    if not text:
                        continue
                    target = standard if role == STANDARD_LABEL_ROLE else other
                    target.setdefault(tag, text)
    return {**other, **standard}


def parse_linkbase_calculations(stored: bytes) -> list[tuple[str, str, str, float]]:
    """(role code, parent tag, child tag, weight) of every calculation arc. The role code is
    the part after the last "role-" ("D431410"), or the whole role URI."""
    arcs = []
    for root in _linkbase_members(stored, "cal"):
        for link in root.iter(f"{LINK}calculationLink"):
            role = str(link.get(f"{XLINK}role", "")).rsplit("role-", 1)[-1]
            locators = _locators(link)
            for arc in link.iter(f"{LINK}calculationArc"):
                parent = locators.get(str(arc.get(f"{XLINK}from")))
                child = locators.get(str(arc.get(f"{XLINK}to")))
                try:
                    weight = float(arc.get("weight", "nan"))
                except ValueError:
                    weight = float("nan")
                if parent and child:
                    arcs.append((role, parent, child, weight))
    return arcs


def parse_linkbase_sheets(stored: bytes) -> dict[str, str]:
    """tag -> statement it is presented in (BS, IS, CIS, CF, CE; the first in SHEET_ORDER when
    it appears in several). Roles that are not DART statement roles (notes) are skipped."""
    found: dict[str, set[str]] = {}
    for root in _linkbase_members(stored, "pre"):
        for link in root.iter(f"{LINK}presentationLink"):
            match = re.search(r"role-D(\d)", str(link.get(f"{XLINK}role", "")))
            sheet = ROLE_SHEETS.get(match.group(1), "") if match else ""
            if not sheet:
                continue
            for tag in _locators(link).values():
                found.setdefault(tag, set()).add(sheet)
    return {tag: next(sheet for sheet in SHEET_ORDER if sheet in sheets) for tag, sheets in found.items()}


def _local_name(qualified: str | None) -> str:
    text = str(qualified or "")
    if "}" in text:
        text = text.rsplit("}", 1)[1]
    return text.rsplit(":", 1)[-1]


def parse_annual_instance(
    instance: bytes, fiscal_end: str
) -> dict[str, dict[str, tuple[float, str]]]:
    """Statement values for the fiscal year ending on fiscal_end (YYYYMMDD).

    Returns {"110"|"120": {output_column: (value, tag)}}. Only contexts whose
    single dimension member is the consolidated or separate statement member
    are used; instant items must be dated fiscal_end and duration items must
    end on fiscal_end and span about one year.
    """
    return parse_instance(instance, fiscal_end, ANNUAL_DURATION_DAYS)


def parse_instance(
    instance: bytes, period_end: str, duration_days: tuple[int, int]
) -> dict[str, dict[str, tuple[float, str]]]:
    """Statement values for the period ending on period_end (YYYYMMDD).

    Same as parse_annual_instance, but duration items must span duration_days
    (inclusive day range from start to end), e.g. QUARTER_DURATION_DAYS for the
    three months of a quarterly report or YTD_DURATION_DAYS[code] for its
    fiscal-year-to-date values.
    """
    end = pd.Timestamp(period_end).normalize()
    root = ET.fromstring(instance)
    contexts: dict[str, tuple[str, str]] = {}
    for context in root.findall(f"{{{XBRL_INSTANCE_NS}}}context"):
        members = [_local_name(member.text) for member in context.iter(XBRL_DIMENSION_MEMBER)]
        if len(members) != 1 or members[0] not in STATEMENT_MEMBERS:
            continue
        period = context.find(f"{{{XBRL_INSTANCE_NS}}}period")
        if period is None:
            continue
        instant = period.findtext(f"{{{XBRL_INSTANCE_NS}}}instant")
        start = period.findtext(f"{{{XBRL_INSTANCE_NS}}}startDate")
        stop = period.findtext(f"{{{XBRL_INSTANCE_NS}}}endDate")
        try:
            if instant:
                if pd.Timestamp(instant.strip()).normalize() != end:
                    continue
                kind = "instant"
            elif start and stop:
                if pd.Timestamp(stop.strip()).normalize() != end:
                    continue
                days = (end - pd.Timestamp(start.strip()).normalize()).days
                if not duration_days[0] <= days <= duration_days[1]:
                    continue
                kind = "duration"
            else:
                continue
        except (ValueError, TypeError):
            continue
        contexts[str(context.get("id"))] = (STATEMENT_MEMBERS[members[0]], kind)

    wanted: dict[str, tuple[str, str]] = {}
    for column, tags in ITEM_TAGS.items():
        kind = "instant" if column in INSTANT_ITEMS else "duration"
        for tag in tags:
            wanted[tag] = (column, kind)
    for column, tags in SUM_FALLBACK_TAGS.items():
        for tag in tags:
            wanted[tag] = (column, "duration")

    facts: dict[tuple[str, str], float] = {}
    for element in root:
        tag = _local_name(element.tag)
        if tag not in wanted:
            continue
        context = contexts.get(str(element.get("contextRef")))
        if context is None or context[1] != wanted[tag][1]:
            continue
        text = (element.text or "").strip()
        if not text:
            continue
        try:
            value = float(text)
        except ValueError:
            continue
        facts.setdefault((context[0], tag), value)

    result: dict[str, dict[str, tuple[float, str]]] = {}
    for statement in STATEMENT_MEMBERS.values():
        values: dict[str, tuple[float, str]] = {}
        for column, tags in ITEM_TAGS.items():
            for tag in tags:
                if (statement, tag) in facts:
                    values[column] = (facts[(statement, tag)], tag)
                    break
            if column not in values and column in SUM_FALLBACK_TAGS:
                owners_tag, minority_tag = SUM_FALLBACK_TAGS[column]
                if (statement, owners_tag) in facts:
                    values[column] = (
                        facts[(statement, owners_tag)] + facts.get((statement, minority_tag), 0.0),
                        "owners+noncontrolling",
                    )
        if values:
            result[statement] = values
    return result


def tag_family(namespace: str) -> str:
    """Short prefix of an XBRL element namespace, matching the DART bulk files' item codes.

    IFRS (2010 "ifrs" and later "ifrs-full") -> "ifrs-full"; DART extensions -> "dart" or
    "dart-gcd"; a company's own extension -> "entity<8 digits>"; anything else -> "".
    """
    text = str(namespace or "").rstrip("/")
    last = text.rsplit("/", 1)[-1]
    if last in ("ifrs", "ifrs-full"):
        return "ifrs-full"
    if last in ("dart", "dart-gcd"):
        return last
    if re.fullmatch(r"entity\d+", last):
        return last
    return ""


# Longest duration (days) read as a period's own value by parse_instance_facts: one
# fiscal year with some slack. Shorter fiscal periods (transition years, first years,
# REITs with 3- or 6-month periods) are read as they are.
FACT_MAX_DURATION_DAYS = 400
FACT_Q3_MIN_DAYS = YTD_DURATION_DAYS[Q3_REPORT_CODE][0]


def _unit_currencies(root: ET.Element) -> dict[str, str]:
    """unit id -> ISO 4217 code for single-measure currency units (KRW, USD, ...)."""
    currencies = {}
    for unit in root.findall(f"{{{XBRL_INSTANCE_NS}}}unit"):
        measures = [measure.text or "" for measure in unit.findall(f"{{{XBRL_INSTANCE_NS}}}measure")]
        if len(measures) == 1 and measures[0].strip().lower().startswith("iso4217:"):
            currencies[str(unit.get("id"))] = measures[0].strip().split(":", 1)[1].upper()
    return currencies


def parse_instance_facts(
    instance: bytes, period_ym: str, report_kind: str
) -> tuple[str, str, list[tuple]]:
    """Every numeric fact of a periodic report's own period, by statement.

    period_ym (YYYYMM) is the report period from the filing name; report_kind is "FY"
    (사업보고서), "H1" (반기보고서) or "Q" (분기보고서). Only contexts whose single
    dimension member is the consolidated or separate statement member are read: the
    primary statements and the notes or equity-statement totals tagged the same way;
    the equity-statement matrix (more dimensions) is not read. The period end is the
    latest such instant or end date in period_ym.

    value is the instant value, or the longest duration ending at the period end (up to
    FACT_MAX_DURATION_DAYS): the fiscal year of a 사업보고서 (also when it is shorter or
    longer than 12 months) and the fiscal year to date of a quarterly report. value_3m is
    the 80-100 day duration ending there (quarterly reports only, NaN otherwise). A
    분기보고서 is Q3 when its longest duration is at least FACT_Q3_MIN_DAYS, else Q1.

    Comparative columns: value_prior is the instant at the previous fiscal year end (the day
    before the start of the longest duration), or the longest duration ending on that day (annual
    reports: the previous fiscal year) or in the same month a year earlier (quarterly reports);
    value_prior_3m the 80-100 day duration ending there (quarterly reports).

    Returns (report Q1|H1|Q3|FY, period_end YYYYMMDD, rows) with rows
    (statement "110"|"120", tag "<family>_<name>", value, value_3m, currency, value_prior,
    value_prior_3m); currency is the ISO code of the first value's unit, "" for non-currency
    units. ("", "", []) when no context falls in period_ym.
    """
    if report_kind not in ("FY", "H1", "Q"):
        raise ValueError(f"report_kind must be FY, H1 or Q: {report_kind!r}")
    root = ET.fromstring(instance)
    raw: dict[str, tuple[str, pd.Timestamp, int]] = {}
    other: dict[str, tuple[str, pd.Timestamp, int, pd.Timestamp | None]] = {}
    for context in root.findall(f"{{{XBRL_INSTANCE_NS}}}context"):
        members = [_local_name(member.text) for member in context.iter(XBRL_DIMENSION_MEMBER)]
        if len(members) != 1 or members[0] not in STATEMENT_MEMBERS:
            continue
        period = context.find(f"{{{XBRL_INSTANCE_NS}}}period")
        if period is None:
            continue
        instant = period.findtext(f"{{{XBRL_INSTANCE_NS}}}instant")
        start = period.findtext(f"{{{XBRL_INSTANCE_NS}}}startDate")
        stop = period.findtext(f"{{{XBRL_INSTANCE_NS}}}endDate")
        try:
            if instant:
                end, days, begin = pd.Timestamp(instant.strip()).normalize(), -1, None
            elif start and stop:
                end = pd.Timestamp(stop.strip()).normalize()
                begin = pd.Timestamp(start.strip()).normalize()
                days = (end - begin).days
            else:
                continue
        except (ValueError, TypeError):
            continue
        other[str(context.get("id"))] = (STATEMENT_MEMBERS[members[0]], end, days, begin)
        if end.strftime("%Y%m") != period_ym:
            continue
        raw[str(context.get("id"))] = (STATEMENT_MEMBERS[members[0]], end, days)
    if not raw:
        return "", "", []
    period_end = max(item[1] for item in raw.values())
    durations = [
        days for _, end, days in raw.values()
        if end == period_end and 0 <= days <= FACT_MAX_DURATION_DAYS
    ]
    longest = max(durations) if durations else -1
    quarterly = report_kind != "FY"
    if report_kind == "Q":
        report = "Q3" if longest >= FACT_Q3_MIN_DAYS else "Q1"
    else:
        report = report_kind
    quarter_days = QUARTER_DURATION_DAYS
    # context id -> (statement, slots filled: 0 = value, 1 = value_3m, 3 = value_prior,
    # 4 = value_prior_3m; slot 2 is the currency)
    contexts: dict[str, tuple[str, tuple[int, ...]]] = {}
    for context_id, (statement, end, days) in raw.items():
        if end != period_end:
            continue
        slots = []
        if days < 0 or days == longest:
            slots.append(0)
        if quarterly and quarter_days[0] <= days <= quarter_days[1]:
            slots.append(1)
        if slots:
            contexts[context_id] = (statement, tuple(slots))
    year_starts = [begin for _, end, days, begin in other.values() if end == period_end and days == longest]
    prior_balance_date = min(year_starts) - pd.Timedelta(days=1) if year_starts and longest >= 0 else None
    # The comparative period of an annual report is the previous fiscal year, which ends the day
    # before this one starts (a REIT with six-month years compares with the previous six months);
    # a quarterly report compares with the same months a year earlier.
    if quarterly:
        prior_ym = (period_end - pd.DateOffset(years=1)).strftime("%Y%m")
        prior_flows = [
            (end, days) for _, end, days, _ in other.values()
            if end.strftime("%Y%m") == prior_ym and 0 <= days <= FACT_MAX_DURATION_DAYS
        ]
    else:
        prior_flows = [
            (end, days) for _, end, days, _ in other.values()
            if end == prior_balance_date and 0 <= days <= FACT_MAX_DURATION_DAYS
        ]
    prior_end = max(end for end, _ in prior_flows) if prior_flows else None
    prior_longest = max((days for end, days in prior_flows if end == prior_end), default=-1)
    for context_id, (statement, end, days, _) in other.items():
        slots = []
        if days < 0 and end == prior_balance_date:
            slots.append(3)
        if days >= 0 and end == prior_end:
            if days == prior_longest:
                slots.append(3)
            if quarterly and quarter_days[0] <= days <= quarter_days[1]:
                slots.append(4)
        if slots:
            current = contexts.get(context_id, (statement, ()))
            contexts[context_id] = (statement, (*current[1], *slots))

    units = _unit_currencies(root)
    facts: dict[tuple[str, str], list] = {}
    for element in root:
        context = contexts.get(str(element.get("contextRef")))
        if context is None:
            continue
        text = (element.text or "").strip()
        if not text:
            continue
        try:
            value = float(text)
        except ValueError:
            continue
        qualified = str(element.tag)
        namespace = qualified[1:].split("}", 1)[0] if qualified.startswith("{") else ""
        family = tag_family(namespace)
        if not family:
            continue
        key = (context[0], f"{family}_{_local_name(qualified)}")
        slot = facts.setdefault(key, [np.nan, np.nan, "", np.nan, np.nan])
        for index in context[1]:
            if np.isnan(slot[index]):
                slot[index] = value
                # The currency of the first current-period value.
                if index in (0, 1) and not slot[2]:
                    slot[2] = units.get(str(element.get("unitRef")), "")
    rows = [
        (statement, tag, slot[0], slot[1], slot[2], slot[3], slot[4])
        for (statement, tag), slot in sorted(facts.items())
        if not (np.isnan(slot[0]) and np.isnan(slot[1]))
    ]
    return report, period_end.strftime("%Y%m%d"), rows


# Unit errors (DATA-027): some filings print won amounts under a "thousand won" or
# "million won" unit label, so their XBRL values are 1,000 or 1,000,000 times too
# large. The filing's own comparative column (the previous period) is scaled the same
# way, so comparing it with the values already published for that period finds the
# error at filing time without later information.
UNIT_SCALE_FACTORS = (1_000.0, 1_000_000.0)
UNIT_SCALE_TOLERANCE = 0.1
UNIT_SCALE_MIN_PAIRS = 2


def unit_scale_comparable(comparative: np.ndarray, reference: np.ndarray) -> np.ndarray:
    """Per row: at least UNIT_SCALE_MIN_PAIRS non-missing, non-zero pairs, i.e. unit_scale_factors
    could decide the row."""
    comparative = np.asarray(comparative, dtype="float64")
    reference = np.asarray(reference, dtype="float64")
    valid = np.isfinite(comparative) & np.isfinite(reference) & (comparative != 0) & (reference != 0)
    return valid.sum(axis=1) >= UNIT_SCALE_MIN_PAIRS


def filing_unit_factor(
    balance_factor: np.ndarray, balance_comparable: np.ndarray, flow_factor: np.ndarray
) -> np.ndarray:
    """One factor per filing (a filing's statements share one unit; DATA-027, DATA-032): the
    balance-sheet factor; the flow factor only when the balance sheet could not be compared. A
    flow-only finding against a comparable balance sheet is not used (flow references are
    earlier filings' flows, which can carry an uncorrected error forward)."""
    balance_factor = np.asarray(balance_factor, dtype="float64")
    flow_factor = np.asarray(flow_factor, dtype="float64")
    return np.where(balance_factor != 1.0, balance_factor,
                    np.where(np.asarray(balance_comparable, dtype=bool), 1.0, flow_factor))


def unit_scale_factors(comparative: np.ndarray, reference: np.ndarray) -> np.ndarray:
    """Per row 1000.0 or 1000000.0 when the filing looks scaled up, else 1.0.

    comparative and reference are (rows, items) arrays of the same items: the
    filing's comparative figures and the values already published for that
    period. Pairs with a missing or zero value are skipped. A row needs at least
    UNIT_SCALE_MIN_PAIRS pairs whose median ratio is within UNIT_SCALE_TOLERANCE
    of a factor. A row scaled down (the earlier value was the wrong one) is 1.0:
    only the filing being checked is corrected.
    """
    comparative = np.asarray(comparative, dtype="float64")
    reference = np.asarray(reference, dtype="float64")
    valid = np.isfinite(comparative) & np.isfinite(reference) & (comparative != 0) & (reference != 0)
    ratio = np.where(valid, np.abs(comparative) / np.where(valid, np.abs(reference), 1.0), np.nan)
    pairs = valid.sum(axis=1)
    factors = np.ones(len(ratio), dtype="float64")
    enough = pairs >= UNIT_SCALE_MIN_PAIRS
    if not enough.any():
        return factors
    median = np.full(len(ratio), np.nan)
    median[enough] = np.nanmedian(ratio[enough], axis=1)
    for factor in UNIT_SCALE_FACTORS:
        factors[enough & (np.abs(median / factor - 1.0) <= UNIT_SCALE_TOLERANCE)] = factor
    return factors
