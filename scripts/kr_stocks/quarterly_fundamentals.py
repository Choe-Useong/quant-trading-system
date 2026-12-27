"""Point-in-time quarterly fundamentals for the KR stock cache (build option --include-quarterly).

Input (update_kr_stock_fundamentals.py):
- fundamental_quarterly_values.parquet: one row per filing (rcept_no) and statement. Q1, half-year
  and Q3 reports come from fnlttMultiAcnt (latest version) and the XBRL of other versions; annual
  reports come from fnlttMultiAcnt (final version).
- fundamental_xbrl_values.parquet: the other annual-report versions (originals and intermediate
  corrections), used as annual events in the same way.
- fundamental_disclosures.parquet: the filing date of each rcept_no.

Each filing becomes one event, active from the day after max(list filing date, rcept_no date).
The consolidated statement is used when the filing has one, otherwise the separate statement.
Values that combine filings (Q4 = annual - Q3 year-to-date, TTM) only use filings of the same
statement type that were already active, so no later information enters an event. One exception: a
consolidated TTM whose previous fiscal year exists only in the separate statement uses it when the filing's
comparative matches the company's own earlier filing, item by item (_switched_previous_year).

- q_*: the latest quarter's three months; Q4 comes from the annual report.
- ttm_*: year-to-date + previous fiscal year - previous year's same year-to-date (the filing's
  own comparative column); the annual report itself for Q4.
- q_*_yoy: change against the same quarter a year earlier as printed in the filing.
- Unit errors (DATA-027, DATA-032) use dart_xbrl.unit_scale_factors: the filing's comparative column
  against the values already active for that earlier period, processed in period order; one factor
  per filing (the balance-sheet finding; the flow finding only when the balance sheet cannot be
  compared). With the builder's annual events, those values are the balance-sheet reference when no
  earlier quarterly event is, and annual reports take their annual filing's factor.
- Amounts of filings not reported in KRW are left missing; ratios are kept.
- Fact items (fact_inputs, from the facts table; dart_bulk_financials.attach_filing_facts with the
  same rules as the annual fact items): fundamental_fact_q_<name> and, for flow items,
  fundamental_fact_ttm_<name>. A quarter's three months are the filing's own 3-month value, else
  year-to-date minus the previous quarter's year-to-date; Q4 = annual - Q3 year-to-date. TTM as
  above: year-to-date + previous fiscal year - the filing's own comparative year-to-date
  (value_prior). Balance items keep the filing's value.
"""
from __future__ import annotations

from functools import partial

from typing import Any

import numpy as np
import pandas as pd

from scripts.kr_stocks.dart_xbrl import (
    ANNUAL_REPORT_CODE,
    HALF_REPORT_CODE,
    Q1_REPORT_CODE,
    Q3_REPORT_CODE,
    annual_filing_versions,
    filing_unit_factor,
    quarter_filing_versions,
    unit_scale_comparable,
    unit_scale_factors,
)

FLOW_ITEMS = (
    "fundamental_revenue",
    "fundamental_operating_profit",
    "fundamental_net_income",
    "fundamental_pretax_income",
)
BALANCE_ITEMS = (
    "fundamental_total_assets",
    "fundamental_total_liabilities",
    "fundamental_total_equity",
)
ANNUAL_DURATION_DAYS = (350, 380)
STATEMENT_PREFERENCE = ("110", "120")
PREVIOUS_QUARTER_CODE = {HALF_REPORT_CODE: Q1_REPORT_CODE, Q3_REPORT_CODE: HALF_REPORT_CODE}
# A quarter's three months and the year-to-date difference may differ by restatement; larger
# gaps are only counted in the diagnostics.
YTD_CHECK_TOLERANCE = 0.01
# First short fiscal year (spin-off or new company): the next year's comparative year-to-date is used
# only when it is within this ratio of the company's own earlier filing of that period. Restated
# comparatives differed by up to about 2% (267250 2018 Q3); comparatives that include the predecessor's
# months differ by 20% or more.
FIRST_YEAR_COMPARATIVE_TOLERANCE = 0.05
# A company that switched from separate only last year to consolidated this year has its previous fiscal
# year only in the separate statement. That year is used for an item when the filing's
# comparative year-to-date of that item equals the company's own filing of that period within this many
# won, so the scope did not change (_switched_previous_year). Restated comparatives (079550 2018 Q3: 562.4억 vs 706.3억)
# fail.
OTHER_STATEMENT = {"110": "120", "120": "110"}
STATEMENT_SWITCH_TOLERANCE = 1.0
# Report label of the facts table per report code (fact items read filings that are not events, see
# _facts_only_filings).
REPORT_BY_CODE = {Q1_REPORT_CODE: "Q1", HALF_REPORT_CODE: "H1", Q3_REPORT_CODE: "Q3", ANNUAL_REPORT_CODE: "FY"}

# Output frame -> True for amounts (missing for non-KRW filings), False for ratios and flags.
QUARTERLY_FRAMES: dict[str, bool] = {
    "fundamental_q_revenue": True,
    "fundamental_q_operating_profit": True,
    "fundamental_q_net_income": True,
    "fundamental_ttm_revenue": True,
    "fundamental_ttm_operating_profit": True,
    "fundamental_ttm_net_income": True,
    "fundamental_q_revenue_yoy": False,
    "fundamental_q_operating_profit_yoy": False,
    "fundamental_q_net_income_yoy": False,
    "fundamental_ttm_roe": False,
    "fundamental_ttm_operating_margin": False,
    "fundamental_q_total_assets": True,
    "fundamental_q_total_liabilities": True,
    "fundamental_q_total_equity": True,
    "fundamental_q_period_end": False,
    "fundamental_q_available": False,
}
FRAME_FLOW_ITEMS = FLOW_ITEMS[:3]
# YYYYMMDD needs more digits than float32 keeps.
FLOAT64_FRAMES = frozenset({"fundamental_q_period_end"})

_DATE_COLUMNS = ("period_start", "period_end", "prior_balance_date", "prior_period_end")
_FLOW_COLUMNS = tuple(
    f"{item}{suffix}" for item in FLOW_ITEMS for suffix in ("_3m", "_ytd", "_prior_3m", "_prior_ytd")
)
_BALANCE_COLUMNS = (*BALANCE_ITEMS, *(f"{item}_prior" for item in BALANCE_ITEMS))
_KEY_COLUMNS = ("rcept_no", "corp_code", "stock_code", "reprt_code", "statement", "currency", "source")
ANNUAL_EVENTS_SOURCE = "annual_events"


def _code(value: object) -> str:
    text = str(value or "").strip()
    return text.zfill(6) if text.isdigit() else text


def _dates(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series.astype(str).str.replace(r"\D", "", regex=True), format="%Y%m%d", errors="coerce")


def _quarterly_rows(values: pd.DataFrame) -> pd.DataFrame:
    rows = values[values["status"].astype(str).eq("ok")].copy()
    for column in _KEY_COLUMNS:
        rows[column] = rows[column].fillna("").astype(str).str.strip()
    for column in _DATE_COLUMNS:
        rows[column] = _dates(rows[column])
    for column in (*_FLOW_COLUMNS, *_BALANCE_COLUMNS):
        rows[column] = pd.to_numeric(rows[column], errors="coerce").astype("float64")
    return rows[[*_KEY_COLUMNS, *_DATE_COLUMNS, *_FLOW_COLUMNS, *_BALANCE_COLUMNS]]


def _period_currency(rows: pd.DataFrame, quarterly_rows: pd.DataFrame) -> pd.Series:
    """Currency of the company's quarterly-file filing whose period end is nearest (the final
    annual report of the same period when present). Some companies changed reporting currency,
    so one currency per company would mislabel the years before or after the change."""
    out = pd.Series("", index=rows.index, dtype=object)
    left = rows[["corp_code", "period_end"]].assign(_row=rows.index).dropna(subset=["period_end"])
    right = quarterly_rows.loc[
        quarterly_rows["currency"].ne("") & quarterly_rows["period_end"].notna(),
        ["corp_code", "period_end", "currency", "reprt_code"],
    ]
    if left.empty or right.empty:
        return out
    # Annual rows first, so the same period's annual report wins over a quarter with the same end.
    right = right.assign(_annual=right["reprt_code"].ne(ANNUAL_REPORT_CODE)).sort_values(
        ["period_end", "_annual"], kind="mergesort"
    ).drop_duplicates(["corp_code", "period_end"], keep="first")
    merged = pd.merge_asof(
        left.sort_values("period_end", kind="mergesort"),
        right[["corp_code", "period_end", "currency"]],
        on="period_end",
        by="corp_code",
        direction="nearest",
    )
    out.loc[merged["_row"].to_numpy()] = merged["currency"].fillna("").to_numpy()
    return out


def _annual_version_rows(
    xbrl_values: pd.DataFrame, known_rcept: set[str], quarterly_rows: pd.DataFrame
) -> pd.DataFrame:
    """Earlier annual-report versions from the annual XBRL file, in the quarterly row layout."""
    rows = xbrl_values[xbrl_values["status"].astype(str).eq("ok")].copy()
    rows["rcept_no"] = rows["rcept_no"].astype(str).str.strip()
    rows = rows[~rows["rcept_no"].isin(known_rcept)]
    rows["corp_code"] = rows["corp_code"].astype(str).str.strip()
    stock_codes = quarterly_rows.groupby("corp_code", sort=False)["stock_code"].last()
    rows = rows[rows["corp_code"].isin(stock_codes.index)].copy()
    rows["stock_code"] = rows["corp_code"].map(stock_codes)
    rows["period_end"] = _dates(rows["basDt"])
    rows["currency"] = _period_currency(rows, quarterly_rows)
    out = pd.DataFrame(
        {
            "rcept_no": rows["rcept_no"],
            "corp_code": rows["corp_code"],
            "stock_code": rows["stock_code"],
            "reprt_code": ANNUAL_REPORT_CODE,
            "statement": rows["statement"].astype(str).str.strip(),
            "currency": rows["currency"],
            "source": "annual_xbrl",
            # The XBRL parser only takes duration facts of 350-380 days for annual reports.
            "period_start": pd.NaT,
            "period_end": rows["period_end"],
            "prior_balance_date": _dates(rows["prior_end"]),
            "prior_period_end": _dates(rows["prior_end"]),
        }
    )
    for item in FLOW_ITEMS:
        out[f"{item}_3m"] = np.nan
        out[f"{item}_ytd"] = pd.to_numeric(rows[item], errors="coerce")
        out[f"{item}_prior_3m"] = np.nan
        out[f"{item}_prior_ytd"] = pd.to_numeric(rows[f"{item}_prior"], errors="coerce")
    for item in BALANCE_ITEMS:
        out[item] = pd.to_numeric(rows[item], errors="coerce")
        out[f"{item}_prior"] = pd.to_numeric(rows[f"{item}_prior"], errors="coerce")
    return out.reset_index(drop=True)


def _choose_statement(rows: pd.DataFrame) -> pd.DataFrame:
    value_columns = [*(f"{item}_ytd" for item in FLOW_ITEMS), *BALANCE_ITEMS]
    rows = rows[rows[value_columns].notna().any(axis=1)].copy()
    rows["_rank"] = rows["statement"].map({code: rank for rank, code in enumerate(STATEMENT_PREFERENCE)})
    rows = rows.dropna(subset=["_rank"]).sort_values(["rcept_no", "_rank"], kind="mergesort")
    return rows.drop_duplicates("rcept_no", keep="first").drop(columns="_rank")


def _activation(rows: pd.DataFrame, disclosures: pd.DataFrame) -> pd.Series:
    listed = disclosures[["rcept_no", "rcept_dt"]].copy()
    listed["rcept_no"] = listed["rcept_no"].astype(str).str.strip()
    listed = listed.drop_duplicates("rcept_no", keep="last").set_index("rcept_no")["rcept_dt"]
    list_date = _dates(rows["rcept_no"].map(listed).fillna(""))
    number_date = _dates(rows["rcept_no"].str.slice(0, 8))
    filed = pd.concat([list_date, number_date], axis=1).max(axis=1)
    return filed + pd.Timedelta(days=1)


def _lookup(
    events: pd.DataFrame,
    references: pd.DataFrame,
    *,
    key: str,
    columns: list[str],
    reference_key: str = "period_end",
    extra_by: tuple[str, ...] = (),
) -> pd.DataFrame:
    """Values of the latest reference event (same company and statement) whose reference_key
    equals the event's key and that was active by the event's activation date."""
    out = pd.DataFrame(np.nan, index=events.index, columns=columns)
    if references.empty or events.empty:
        return out
    by = ["corp_code", "statement", *extra_by]
    left = events[[*by, key, "activation_date"]].copy()
    left["_row"] = events.index
    left = left.dropna(subset=[key, "activation_date"])
    right = references[[*by, reference_key, "activation_date", *columns]].dropna(
        subset=[reference_key, "activation_date"]
    )
    right = right.rename(columns={reference_key: key})
    if left.empty or right.empty:
        return out
    merged = pd.merge_asof(
        left.sort_values("activation_date", kind="mergesort"),
        right.sort_values("activation_date", kind="mergesort"),
        on="activation_date",
        by=[*by, key],
        direction="backward",
        allow_exact_matches=True,
    )
    out.loc[merged["_row"].to_numpy(), columns] = merged[columns].to_numpy(dtype="float64")
    return out


def annual_report_rows(annual_events: pd.DataFrame, currency: pd.Series) -> pd.DataFrame:
    """The builder's annual events (one statement per filing, unit-corrected with --fix-unit-scale;
    the builder passes full fiscal years only, as these rows have no period start) as annual-report
    rows in the quarterly row layout. They carry no comparative column; the previous balance date is
    the period end a year earlier."""
    period_end = _dates(annual_events["basDt"])
    out = pd.DataFrame(
        {
            "rcept_no": annual_events["rcept_no"].astype(str).str.strip(),
            "corp_code": annual_events["corp_code"].astype(str).str.strip(),
            "stock_code": annual_events["stock_code"].astype(str),
            "reprt_code": ANNUAL_REPORT_CODE,
            "statement": annual_events["fnclDcd"].astype(str).str.strip(),
            "currency": currency.astype(str).to_numpy(),
            "source": ANNUAL_EVENTS_SOURCE,
            "period_start": pd.NaT,
            "period_end": period_end,
            "prior_balance_date": period_end - pd.DateOffset(years=1),
            "prior_period_end": period_end - pd.DateOffset(years=1),
        }
    )
    for item in FLOW_ITEMS:
        out[f"{item}_3m"] = np.nan
        out[f"{item}_ytd"] = pd.to_numeric(annual_events[item], errors="coerce").to_numpy(dtype="float64")
        out[f"{item}_prior_3m"] = np.nan
        out[f"{item}_prior_ytd"] = np.nan
    for item in BALANCE_ITEMS:
        out[item] = pd.to_numeric(annual_events[item], errors="coerce").to_numpy(dtype="float64")
        out[f"{item}_prior"] = np.nan
    return out[[*_KEY_COLUMNS, *_DATE_COLUMNS, *_FLOW_COLUMNS, *_BALANCE_COLUMNS]].reset_index(drop=True)


def _annual_balance_reference(group: pd.DataFrame, annual: pd.DataFrame) -> pd.DataFrame:
    """Balance-sheet values of the annual events (already unit-corrected) at each filing's
    prior_balance_date: the latest annual event of the same company and statement active by the
    filing's activation date, in the filing's currency (a KRW/USD rate near 1,000 would look like a
    unit error)."""
    out = pd.DataFrame(np.nan, index=group.index, columns=list(BALANCE_ITEMS))
    left = group[["stock_code", "statement", "currency", "prior_balance_date", "activation_date"]].copy()
    left["_row"] = group.index
    left = left.dropna(subset=["prior_balance_date", "activation_date"])
    right = annual.dropna(subset=["prior_balance_date", "activation_date"]).copy()
    if left.empty or right.empty:
        return out
    # merge_asof needs the same datetime unit on both sides.
    for frame in (left, right):
        for column in ("prior_balance_date", "activation_date"):
            frame[column] = frame[column].astype("datetime64[ns]")
    merged = pd.merge_asof(
        left.sort_values("activation_date", kind="mergesort"),
        right.sort_values("activation_date", kind="mergesort"),
        on="activation_date",
        by=["stock_code", "statement", "currency", "prior_balance_date"],
        direction="backward",
        allow_exact_matches=True,
    )
    out.loc[merged["_row"].to_numpy(), list(BALANCE_ITEMS)] = merged[list(BALANCE_ITEMS)].to_numpy(dtype="float64")
    return out


def _fix_unit_scale(
    events: pd.DataFrame, annual_unit_reference: dict[str, Any] | None = None
) -> tuple[pd.DataFrame, dict[str, object]]:
    """Divide filings whose comparative column is 1,000x / 1,000,000x the values already active
    for that earlier period (DATA-027 rule), processing periods in order so corrected values are
    the references of later periods. One factor per filing (dart_xbrl.filing_unit_factor).

    annual_unit_reference (optional): {"events": annual events with stock_code, statement, currency,
    prior_balance_date (their period end), activation_date and BALANCE_ITEMS, already corrected;
    "factors": {rcept_no: factor of every annual filing the annual check could decide, 1.0 included}}. The annual values are the
    balance-sheet reference when no earlier quarterly event gives one, and an annual report takes
    the factor of the same filing in the annual events (DATA-032)."""
    flow_value_columns = [f"{item}{suffix}" for item in FLOW_ITEMS for suffix in ("_3m", "_ytd", "_prior_3m", "_prior_ytd")]
    balance_value_columns = [*BALANCE_ITEMS, *(f"{item}_prior" for item in BALANCE_ITEMS)]
    done: dict[pd.Timestamp, pd.DataFrame] = {}
    corrected: list[dict[str, object]] = []
    checked = 0
    for period_end, group in events.groupby("period_end", sort=True):
        group = group.copy()
        needed = set(group["prior_balance_date"].dropna()) | set(group["prior_period_end"].dropna())
        parts = [done[key] for key in needed if key in done]
        references = pd.concat(parts) if parts else events.iloc[0:0]
        # Same currency only: a KRW/USD rate near 1,000 would look like a unit error.
        balance_reference = _lookup(
            group, references, key="prior_balance_date", columns=list(BALANCE_ITEMS), extra_by=("currency",)
        )
        if annual_unit_reference is not None:
            missing = balance_reference.isna().all(axis=1)
            if missing.any():
                fallback = _annual_balance_reference(group, annual_unit_reference["events"])
                balance_reference.loc[missing] = fallback.loc[missing]
        balance_comparative = group[[f"{item}_prior" for item in BALANCE_ITEMS]].to_numpy(dtype="float64")
        balance_factor = unit_scale_factors(balance_comparative, balance_reference.to_numpy(dtype="float64"))
        balance_comparable = unit_scale_comparable(balance_comparative, balance_reference.to_numpy(dtype="float64"))
        flow_reference = _lookup(
            group,
            references,
            key="prior_period_end",
            columns=[f"{item}_ytd" for item in FLOW_ITEMS],
            extra_by=("currency",),
        )
        flow_factor = unit_scale_factors(
            group[[f"{item}_prior_ytd" for item in FLOW_ITEMS]].to_numpy(dtype="float64"),
            flow_reference.to_numpy(dtype="float64"),
        )
        checked += int(balance_reference.notna().any(axis=1).sum() + flow_reference.notna().any(axis=1).sum())
        factor = filing_unit_factor(balance_factor, balance_comparable, flow_factor)
        if annual_unit_reference is not None:
            annual_factor = group["rcept_no"].map(annual_unit_reference["factors"]).to_numpy(dtype="float64")
            from_annual = group["reprt_code"].eq(ANNUAL_REPORT_CODE).to_numpy() & ~np.isnan(annual_factor)
            factor = np.where(from_annual, annual_factor, factor)
        # Rows taken from the builder's annual events are already corrected (DATA-034).
        already = group["source"].eq(ANNUAL_EVENTS_SOURCE).to_numpy()
        factor = np.where(already, 1.0, factor)
        balance_factor = np.where(already, 1.0, balance_factor)
        flow_factor = np.where(already, 1.0, flow_factor)
        group[balance_value_columns] = group[balance_value_columns].div(factor, axis=0)
        group[flow_value_columns] = group[flow_value_columns].div(factor, axis=0)
        fixed = (factor != 1.0) | (balance_factor != 1.0) | (flow_factor != 1.0)
        for row, applied, balance, flow in zip(
            group.loc[fixed, ["rcept_no", "stock_code", "statement"]].to_dict("records"),
            factor[fixed],
            balance_factor[fixed],
            flow_factor[fixed],
        ):
            corrected.append({**row, "period_end": str(period_end.date()), "factor": float(applied),
                              "balance_factor": float(balance), "flow_factor": float(flow)})
        done[period_end] = group
    fixed_events = pd.concat(done.values()).loc[events.index] if done else events
    applied = sum(item["factor"] != 1.0 for item in corrected)
    return fixed_events, {"checked_comparisons": checked, "corrected_filings": applied,
                          "flagged_filings": len(corrected), "corrected": corrected}


def _attach_quarterly_facts(
    events: pd.DataFrame, is_annual: pd.Series, fact_inputs: dict[str, Any]
) -> tuple[pd.DataFrame, list[str], dict[str, object]]:
    """events with fundamental_fact_q_<name> / fundamental_fact_ttm_<name> columns (see the module
    docstring), the added column names and diagnostics. events are already unit-corrected."""
    from scripts.kr_stocks.dart_bulk_financials import (
        FACT_COLUMN_PREFIX,
        UNIT_CHECK_TAGS,
        apply_owners_orientation,
        attach_filing_facts,
        attachment_fact_receipts,
        fact_tags_needed,
        source_values,
    )

    items: dict[str, str] = fact_inputs["items"]
    facts = fact_inputs["facts"]
    key = pd.DataFrame({
        "stock_code": events["stock_code"].astype(str).to_numpy(),
        "period_end": events["period_end"].dt.strftime("%Y%m%d").to_numpy(),
        "statement": events["statement"].astype(str).to_numpy(),
        "rcept_no": events["rcept_no"].astype(str).to_numpy(),
    })
    reference_columns = {
        "fundamental_total_assets": "fundamental_total_assets",
        "fundamental_total_liabilities": "fundamental_total_liabilities",
        "fundamental_total_equity": "fundamental_total_equity",
        "fundamental_revenue": "fundamental_revenue_ytd",
        "fundamental_net_income": "fundamental_net_income_ytd",
    }
    reference = events[[reference_columns[column] for column in UNIT_CHECK_TAGS]].to_numpy(dtype="float64")
    attachment_stats = None
    if fact_inputs.get("filing_versions") is not None:
        # Attachment filings carry no financial-statement XBRL (DATA-047); the substituted number is
        # used for the year-to-date, three-month and comparative columns alike.
        receipts, attachment_stats = attachment_fact_receipts(key, reference, facts, fact_inputs["filing_versions"])
        key["rcept_no"] = receipts
    foreign = events["currency"].ne("KRW").to_numpy()
    # Flows of a short fiscal year are not a year; the first short year keeps them for the next year's
    # TTM (_after_first_short_year). Its own Q4 and TTM stay missing (_full_year below).
    first_short = _first_short_year(events, is_annual)
    flow_mask = (is_annual & ~events["_full_year"] & ~first_short).to_numpy()
    year_to_date, diagnostics, extra = attach_filing_facts(
        key,
        reference,
        facts,
        items,
        flow_mask=flow_mask,
        foreign=foreign,
        split_rows=fact_inputs.get("split_rows"),
        prior_xbrl_rows=fact_inputs.get("prior_xbrl_rows"),
        calc_pairs=fact_inputs.get("calc_pairs"),
        equity_split_rows=fact_inputs.get("equity_split_rows"),
        total_rows=fact_inputs.get("total_rows"),
        # The comparative below reads the same source, so a filing whose bulk comparative column is
        # empty reads XBRL when that has it (000210 2024 H1, Q3).
        comparative_column="value_prior",
    )
    tags = sorted(fact_tags_needed(items))
    three_months, _ = source_values(key, facts[facts["tag"].isin(tags)], tags, "value_3m", source=extra["source"])
    three_months = three_months.div(extra["factor"], axis=0)
    three_months.loc[foreign] = np.nan
    # The three-month column is read without the owners rules; swapped owners / NCI codes (DATA-049)
    # are read the way the year-to-date column decided.
    three_months = apply_owners_orientation(three_months, extra["owners_orientation"])
    # The filing's comparative year-to-date: same source, unit factor and rules (owners split and
    # no-NCI checks run again on the comparative column).
    prior_year_to_date, prior_diagnostics, _ = attach_filing_facts(
        key,
        reference,
        facts,
        items,
        flow_mask=flow_mask,
        foreign=foreign,
        split_rows=fact_inputs.get("split_rows_prior"),
        prior_xbrl_rows=fact_inputs.get("prior_xbrl_rows_prior"),
        calc_pairs=fact_inputs.get("calc_pairs_prior"),
        total_rows=fact_inputs.get("total_rows_prior"),
        value_column="value_prior",
        source=extra["source"],
        factor=extra["factor"],
    )

    flow = {name: tag for name, tag in items.items() if tag in extra["flow_tags"]}
    ytd_columns = {name: f"_fact_{name}_ytd" for name in flow}
    events = events.assign(**{
        column: year_to_date[flow[name]].to_numpy() for name, column in ytd_columns.items()
    })
    columns = list(ytd_columns.values())
    code = events["reprt_code"]
    previous_quarter = _lookup(
        events.assign(_previous_code=code.map(PREVIOUS_QUARTER_CODE).fillna("")),
        events.assign(_previous_code=code),
        key="prior_balance_date",
        reference_key="prior_balance_date",
        columns=columns,
        extra_by=("_previous_code", "currency"),
    )
    third_quarter = _lookup(
        events, events[code.eq(Q3_REPORT_CODE)], key="prior_balance_date",
        reference_key="prior_balance_date", columns=columns, extra_by=("currency",),
    )
    annual = events[is_annual & events["_full_year"]]
    previous_year = _lookup(events, annual, key="prior_balance_date", columns=columns, extra_by=("currency",))
    read_filing = partial(_facts_only_filings, fact_inputs=fact_inputs, items=items,
                          columns={flow[name]: column for name, column in ytd_columns.items()})
    # The previous annual filing's other statement (one statement per filing is an event) where the
    # event's own statement has no annual event: 079550 2018 H1/Q3 separate, FY2017 consolidated. Same
    # statement throughout, so the usual TTM. Only where that filing's two statements have the same net
    # income: a separate event that exists because the consolidated values are missing (004990 2016 Q3,
    # FY2015 consolidated 791.6억, separate 368.3억) is not given a separate year.
    # The filing's unit factor (the main call's) is applied to its other statement too: both statements
    # of a filing written x1000 agree with each other (079550 FY2018 separate facts are x1e6).
    annual_factor = pd.Series(extra["factor"], index=events.index).loc[annual.index].to_numpy()
    other_annual = (_other_statement_annual(annual, read_filing, annual_factor) if columns
                    else annual.iloc[:0].assign(_agrees=np.nan))
    # Looked up with the failing filings too, so an amendment that fails is not replaced by its
    # original (080440 FY2020: original agrees, amendment does not).
    other_year = _lookup(events, other_annual, key="prior_balance_date", columns=[*columns, "_agrees"],
                         extra_by=("currency",))
    other_year = other_year[columns].where(other_year["_agrees"].eq(1.0), axis=0)
    other_year = other_year.where(previous_year.isna())
    previous_year = previous_year.where(previous_year.notna(), other_year)
    switched = pd.DataFrame(np.nan, index=events.index, columns=columns)
    own_from_facts = events.iloc[:0]
    if "_statement_switch" in events and columns:
        # Each fact item is checked on its own comparative (owners net income differs from net income
        # where the other statement has non-controlling interests). The earlier filing may be missing
        # from the events (the quarterly values start in 2016): it is then read from the facts table
        # (000240 2016 Q1-Q3 consolidated comparatives = the 2015 separate XBRL filings to the won).
        switch = events["_statement_switch"].astype(bool)
        comparative = pd.DataFrame(
            {ytd_columns[name]: prior_year_to_date[flow[name]].to_numpy() for name in flow}, index=events.index)
        own_from_facts = _year_ago_from_facts(events[switch], events, fact_inputs["facts"], read_filing)
        switched = _switched_previous_year(
            events, annual, switch, columns, comparative,
            own_references=pd.concat([events, own_from_facts], ignore_index=True))
        previous_year = previous_year.where(previous_year.notna(), switched)
    first_previous, first_own, first_usable, first_no_prior = _after_first_short_year(
        events, is_annual, first_short, columns)
    out: dict[str, pd.Series] = {}
    counts: dict[str, dict[str, int]] = {}
    is_first = code.eq(Q1_REPORT_CODE)
    for name, tag in items.items():
        values = pd.Series(year_to_date[tag].to_numpy(), index=events.index)
        if name not in flow:
            out[f"{FACT_COLUMN_PREFIX}q_{name}"] = values
            counts[name] = {"q": int(values.notna().sum())}
            continue
        column = ytd_columns[name]
        own = pd.Series(three_months[tag].to_numpy(), index=events.index).where(values.notna())
        difference = values - previous_quarter[column]
        quarter = own.where(own.notna(), values.where(is_first, difference))
        quarter = quarter.where(~is_annual, (values - third_quarter[column]).where(events["_full_year"]))
        prior = pd.Series(prior_year_to_date[tag].to_numpy(), index=events.index).where(values.notna())
        ttm = (values + previous_year[column] - prior).where(~is_annual, values)
        first_year = _first_year_ttm(values, first_previous[column], prior, first_own[column],
                                     first_usable, first_no_prior)
        ttm = ttm.where(ttm.notna(), first_year).where(events["_full_year"])
        out[f"{FACT_COLUMN_PREFIX}q_{name}"] = quarter
        out[f"{FACT_COLUMN_PREFIX}ttm_{name}"] = ttm
        counts[name] = {
            "year_to_date": int(values.notna().sum()),
            "q": int(quarter.notna().sum()),
            "q_from_own_3m": int((~is_annual & own.notna()).sum()),
            "q_from_previous_quarter": int((~is_annual & ~is_first & own.isna() & quarter.notna()).sum()),
            "q4_from_annual": int((is_annual & quarter.notna()).sum()),
            "ttm": int(ttm.notna().sum()),
            "ttm_statement_switch": int((ttm.notna() & switched[column].notna()).sum()),
            "ttm_other_statement_year": int((ttm.notna() & other_year[column].notna()).sum()),
            "ttm_after_first_short_year": int((ttm.notna() & first_year.notna()).sum()),
        }
    events = events.drop(columns=columns).assign(**{
        column: series.replace([np.inf, -np.inf], np.nan) for column, series in out.items()
    })
    extra_diagnostics = {} if attachment_stats is None else {"attachment_filings": attachment_stats}
    extra_diagnostics["facts_only_filings"] = {"other_statement_annual": len(other_annual),
                                               "year_ago_for_switch": len(own_from_facts)}
    return events, list(out), {
        **diagnostics, "quarterly": counts, "comparative": prior_diagnostics, **extra_diagnostics}


def _facts_only_filings(
    rows: pd.DataFrame, *, fact_inputs: dict[str, Any], items: dict[str, str], columns: dict[str, str],
    factor: np.ndarray | None = None,
) -> pd.DataFrame:
    """rows (stock_code, period_end, statement, rcept_no, currency, ...) with the year-to-date of each
    tag in columns (tag -> column) and of NET_INCOME_TAG (_net_income) read from the facts table by
    attach_filing_facts with the rules of the main call. factor: the unit factor per row; without it
    there is no published value to check the unit against (factor 1: a filing a year earlier only
    enters through a comparison to the won, which a scaled filing fails)."""
    from scripts.kr_stocks.dart_bulk_financials import NET_INCOME_TAG, UNIT_CHECK_TAGS, attach_filing_facts

    if rows.empty:
        return rows.assign(_net_income=np.nan, **{column: np.nan for column in columns.values()})
    rows = rows.reset_index(drop=True)
    key = pd.DataFrame({
        "stock_code": rows["stock_code"].astype(str).to_numpy(),
        "period_end": pd.to_datetime(rows["period_end"]).dt.strftime("%Y%m%d").to_numpy(),
        "statement": rows["statement"].astype(str).to_numpy(),
        "rcept_no": rows["rcept_no"].astype(str).to_numpy(),
    })
    values, _, _ = attach_filing_facts(
        key,
        np.full((len(key), len(UNIT_CHECK_TAGS)), np.nan),
        fact_inputs["facts"],
        {**items, "_net_income": NET_INCOME_TAG},
        flow_mask=np.zeros(len(key), dtype=bool),
        foreign=rows["currency"].ne("KRW").to_numpy(),
        split_rows=fact_inputs.get("split_rows"),
        prior_xbrl_rows=fact_inputs.get("prior_xbrl_rows"),
        calc_pairs=fact_inputs.get("calc_pairs"),
        equity_split_rows=fact_inputs.get("equity_split_rows"),
        total_rows=fact_inputs.get("total_rows"),
        factor=None if factor is None else np.asarray(factor, dtype="float64"),
        comparative_column="value_prior",
    )
    return rows.assign(_net_income=values[NET_INCOME_TAG].to_numpy(),
                       **{column: values[tag].to_numpy() for tag, column in columns.items()})


def _other_statement_annual(annual: pd.DataFrame, read_filing, factor: np.ndarray) -> pd.DataFrame:
    """The other statement of each annual event's filing, read from the facts table (read_filing,
    _facts_only_filings, with the filing's unit factor), with _agrees 1.0 where both statements' net
    income agree within STATEMENT_SWITCH_TOLERANCE, else 0.0. Same activation date and period as the event."""
    both = pd.concat([annual, annual.assign(statement=annual["statement"].map(OTHER_STATEMENT).fillna(""))],
                     ignore_index=True)
    read = read_filing(both, factor=np.concatenate([factor, factor]))
    own, other = read.iloc[:len(annual)], read.iloc[len(annual):].reset_index(drop=True)
    agrees = np.abs(own["_net_income"].to_numpy() - other["_net_income"].to_numpy()) <= STATEMENT_SWITCH_TOLERANCE
    return other.assign(_agrees=agrees.astype("float64"))


def _year_ago_from_facts(
    candidates: pd.DataFrame, events: pd.DataFrame, facts: pd.DataFrame, read_filing
) -> pd.DataFrame:
    """Filings of the facts table that are the candidates' own filing a year earlier in the other
    statement (same company, report and currency) and are not events, read by read_filing; activation
    the day after the date in the receipt number (they were filed long before the candidates)."""
    if candidates.empty or "report" not in facts:
        return events.iloc[:0]
    wanted = pd.DataFrame({
        "stock_code": candidates["stock_code"].astype(str).to_numpy(),
        "corp_code": candidates["corp_code"].to_numpy(),
        "reprt_code": candidates["reprt_code"].to_numpy(),
        "currency": candidates["currency"].to_numpy(),
        "statement": candidates["statement"].map(OTHER_STATEMENT).fillna("").to_numpy(),
        "_period": (candidates["period_end"] - pd.DateOffset(years=1)).dt.strftime("%Y%m%d").to_numpy(),
    }).drop_duplicates()
    wanted["report"] = wanted["reprt_code"].map(REPORT_BY_CODE)
    filings = facts[["stock_code", "period_end", "statement", "report", "rcept_no"]].drop_duplicates().astype(str)
    filings = filings.rename(columns={"period_end": "_period"}).merge(
        wanted, on=["stock_code", "_period", "statement", "report"])
    known = set(zip(events["rcept_no"].astype(str), events["statement"].astype(str)))
    filings = filings[[pair not in known for pair in zip(filings["rcept_no"], filings["statement"])]]
    filings = filings.assign(
        period_end=pd.to_datetime(filings["_period"], format="%Y%m%d"),
        activation_date=pd.to_datetime(filings["rcept_no"].str.slice(0, 8), format="%Y%m%d") + pd.Timedelta(days=1),
    ).drop(columns=["_period", "report"])
    return read_filing(filings)


def _first_short_year(events: pd.DataFrame, is_annual: pd.Series) -> pd.Series:
    """Annual reports of a company's first fiscal period when it is shorter than a year (spin-off or
    new company). A short year after earlier periods is a fiscal-year change and is not included: its
    next-year comparatives cover another period."""
    first_end = events.groupby("corp_code")["period_end"].transform("min")
    return is_annual & ~events["_full_year"] & events["period_start"].notna() & first_end.ge(events["period_start"])


def _after_first_short_year(
    events: pd.DataFrame, is_annual: pd.Series, first_short: pd.Series, columns: list[str]
) -> tuple[pd.DataFrame, pd.DataFrame, pd.Series, pd.Series]:
    """Terms of TTM = YTD + previous year - prior YTD for quarterly reports whose previous fiscal year is
    the company's first, short year (start S). With P the report's period end, the last twelve months
    start at W = P + 1 day - 1 year. Usable when S <= W: the short year covers S..FY end and the prior
    YTD must cover S..P - 1 year, so the sum is twelve months; S = W leaves no prior period (prior 0).
    S > W: the company is younger than twelve months and TTM stays missing.

    Returns (short-year values, the company's own filing of P - 1 year starting at S (its YTD
    columns), usable rows, rows with no prior period)."""
    shorts = events[first_short].assign(_short_start=events["period_start"])
    previous = _lookup(events, shorts, key="prior_balance_date", columns=[*columns, "_short_start"],
                       extra_by=("currency",))
    start = pd.to_datetime(previous["_short_start"])
    window_start = events["period_end"] + pd.Timedelta(days=1) - pd.DateOffset(years=1)
    usable = ~is_annual & start.notna() & start.le(window_start)
    no_prior = usable & start.eq(window_start)
    own = _lookup(
        events.assign(_year_ago=events["period_end"] - pd.DateOffset(years=1), _start=start),
        events.assign(_start=events["period_start"]),
        key="_year_ago",
        columns=columns,
        extra_by=("_start", "currency"),
    )
    return previous[columns], own, usable, no_prior


def _first_year_ttm(
    ytd: pd.Series, previous: pd.Series, comparative: pd.Series, own: pd.Series,
    usable: pd.Series, no_prior: pd.Series,
) -> pd.Series:
    """TTM after a first short year (_after_first_short_year): the comparative YTD when it agrees with
    the company's own filing (FIRST_YEAR_COMPARATIVE_TOLERANCE; equal zeros agree), 0 when there is no
    prior period."""
    agrees = (comparative.sub(own).abs() <= FIRST_YEAR_COMPARATIVE_TOLERANCE * own.abs()) & own.notna()
    prior = comparative.where(agrees).where(~no_prior, 0.0)
    return (ytd + previous - prior).where(usable)


def _statement_switch(events: pd.DataFrame, annual: pd.DataFrame, is_annual: pd.Series) -> pd.Series:
    """Consolidated quarterly events whose previous fiscal year has no consolidated annual event but a
    separate one (_switched_previous_year decides per item whether that year is used). No consolidated
    annual report means no subsidiaries at that year end, so the separate year has the same scope once the
    comparative agrees. The other way (separate now, consolidated last year) is not used: a subsidiary held
    only in the last quarter of that year agrees with every year-to-date comparative and still enters the
    year (in the test build 96 of 276 such separate events had owners TTM different from net income TTM)."""
    marked = annual.assign(_has=1.0)
    flipped = events.assign(statement=events["statement"].map(OTHER_STATEMENT).fillna(""))
    has_same = _lookup(events, marked, key="prior_balance_date", columns=["_has"], extra_by=("currency",))["_has"].eq(1.0)
    has_other = _lookup(flipped, marked, key="prior_balance_date", columns=["_has"], extra_by=("currency",))["_has"].eq(1.0)
    return ~is_annual & events["statement"].eq("110") & ~has_same & has_other


def _switched_previous_year(
    events: pd.DataFrame, annual: pd.DataFrame, switch: pd.Series, columns: list[str], comparative: pd.DataFrame,
    own_references: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Per item (columns: year-to-date columns; comparative: the events' comparative of each, same column
    names): the other statement's previous fiscal year where switch and the event's comparative equals
    the company's own filing of that period a year earlier (same report code, other statement, active by
    then) within STATEMENT_SWITCH_TOLERANCE; NaN elsewhere. Each item is checked by itself: net income
    agreeing says nothing about owners net income when the other statement has non-controlling interests
    (002700 2017 H1). The comparative is checked against the earlier filing, not against the same filing's
    other statement: a separate comparative under the cost method differs (000240 2016 Q1 consolidated
    344억, separate 179억). own_references (default events): the filings the earlier one is looked up in."""
    flipped = events.assign(statement=events["statement"].map(OTHER_STATEMENT).fillna(""))
    previous = _lookup(flipped, annual, key="prior_balance_date", columns=columns, extra_by=("currency",))
    own = _lookup(
        flipped.assign(_year_ago=events["period_end"] - pd.DateOffset(years=1)),
        events if own_references is None else own_references,
        key="_year_ago",
        columns=columns,
        extra_by=("reprt_code", "currency"),
    )
    agrees = (comparative[columns] - own).abs() <= STATEMENT_SWITCH_TOLERANCE
    return previous.where(agrees & switch.to_numpy()[:, None])


def _change(current: pd.Series, previous: pd.Series) -> pd.Series:
    out = (current - previous).div(previous.abs().where(previous.ne(0.0)))
    return out.replace([np.inf, -np.inf], np.nan)


def build_quarterly_events(
    quarterly_values: pd.DataFrame,
    annual_xbrl_values: pd.DataFrame | None,
    disclosures: pd.DataFrame,
    market_columns: pd.Index,
    fact_inputs: dict[str, Any] | None = None,
    annual_unit_reference: dict[str, Any] | None = None,
    annual_reports: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, object]]:
    """One event per filing with the QUARTERLY_FRAMES columns, activation_date and period_end.

    annual_unit_reference: see _fix_unit_scale (the builder passes its corrected annual events).

    annual_reports (optional): annual-report rows in the quarterly row layout with source
    ANNUAL_EVENTS_SOURCE (the builder's annual events, see annual_report_rows). For company fiscal
    periods without an annual report in the quarterly source, filings the annual XBRL versions lack are
    added (DATA-034: fnlttMultiAcnt starts in 2016, so FY2015 final and corrected reports were missing
    and 2016 TTM used superseded values).

    fact_inputs: {"facts", "items", "split_rows", "prior_xbrl_rows", "calc_pairs"} as for
    dart_bulk_financials.attach_filing_facts, facts of every report, and the same three loaded with
    value_column="value_prior" ("split_rows_prior", ...), and "equity_split_rows" for owners equity (a
    balance item: its comparative is not used, so no prior rows are needed), "total_rows" and
    "total_rows_prior" (dart_bulk_financials.load_total_rows); adds the fact columns listed in
    diagnostics["fact_items"]["columns"]."""
    rows = _quarterly_rows(quarterly_values)
    if annual_xbrl_values is not None and not annual_xbrl_values.empty:
        rows = pd.concat(
            [rows, _annual_version_rows(annual_xbrl_values, set(rows["rcept_no"]), rows)],
            ignore_index=True,
        )
    added_annual_reports = 0
    if annual_reports is not None and not annual_reports.empty:
        # Only periods without an annual report of the quarterly source itself: its later versions
        # (mostly attachment corrections) are not in the facts table by their own receipt number.
        own = rows["reprt_code"].eq(ANNUAL_REPORT_CODE) & rows["source"].ne("annual_xbrl")
        covered = set(zip(rows.loc[own, "corp_code"], rows.loc[own, "period_end"]))
        uncovered = ~pd.Series(list(zip(annual_reports["corp_code"], annual_reports["period_end"])),
                               index=annual_reports.index).isin(covered)
        extra = annual_reports[uncovered & ~annual_reports["rcept_no"].isin(set(rows["rcept_no"]))]
        added_annual_reports = len(extra)
        rows = pd.concat([rows, extra[rows.columns]], ignore_index=True)
    rows["stock_code"] = rows["stock_code"].map(_code)
    events = _choose_statement(rows)
    events["activation_date"] = _activation(events, disclosures)
    events = events[events["stock_code"].isin(set(market_columns))]
    events = events.dropna(subset=["activation_date", "period_end"]).reset_index(drop=True)
    is_annual = events["reprt_code"].eq(ANNUAL_REPORT_CODE)
    days = (events["period_end"] - events["period_start"]).dt.days
    events["_full_year"] = ~is_annual | days.isna() | days.between(*ANNUAL_DURATION_DAYS)

    events, unit_diagnostics = _fix_unit_scale(events, annual_unit_reference)

    annual = events[is_annual & events["_full_year"]]
    third = events[events["reprt_code"].eq(Q3_REPORT_CODE)]
    # Combined values only use filings in the same currency (a currency switch leaves them missing).
    previous_year = _lookup(
        events,
        annual,
        key="prior_balance_date",
        columns=[f"{item}_ytd" for item in FLOW_ITEMS],
        extra_by=("currency",),
    )
    statement_switch = _statement_switch(events, annual, is_annual)
    events["_statement_switch"] = statement_switch
    ytd_columns = [f"{item}_ytd" for item in FLOW_ITEMS]
    switched = _switched_previous_year(
        events, annual, statement_switch, ytd_columns,
        events[[f"{item}_prior_ytd" for item in FLOW_ITEMS]].set_axis(ytd_columns, axis=1))
    previous_year = previous_year.where(previous_year.notna(), switched)
    third_quarter = _lookup(
        events,
        third,
        key="prior_balance_date",
        reference_key="prior_balance_date",
        columns=[*(f"{item}_ytd" for item in FLOW_ITEMS), *(f"{item}_prior_ytd" for item in FLOW_ITEMS)],
        extra_by=("currency",),
    )
    # The comparative Q4 of an annual report is prior FY - Q3 prior YTD, which is only a quarter
    # when the prior fiscal year was a full year.
    short_years = events[is_annual & ~events["_full_year"]].assign(_short_year=1.0)
    after_short_year = _lookup(events, short_years, key="prior_balance_date", columns=["_short_year"])[
        "_short_year"
    ].eq(1.0)
    first_short = _first_short_year(events, is_annual)
    first_previous, first_own, first_usable, first_no_prior = _after_first_short_year(
        events, is_annual, first_short, [f"{item}_ytd" for item in FRAME_FLOW_ITEMS])
    for item in FRAME_FLOW_ITEMS:
        name = item.removeprefix("fundamental_")
        ytd, prior_ytd = events[f"{item}_ytd"], events[f"{item}_prior_ytd"]
        three_months = events[f"{item}_3m"].where(
            events["reprt_code"].ne(Q1_REPORT_CODE) | events[f"{item}_3m"].notna(), ytd
        )
        prior_three_months = events[f"{item}_prior_3m"].where(
            events["reprt_code"].ne(Q1_REPORT_CODE) | events[f"{item}_prior_3m"].notna(), prior_ytd
        )
        three_months = three_months.where(~is_annual, ytd - third_quarter[f"{item}_ytd"])
        prior_three_months = prior_three_months.where(
            ~is_annual, (prior_ytd - third_quarter[f"{item}_prior_ytd"]).where(~after_short_year)
        )
        ttm = (ytd + previous_year[f"{item}_ytd"] - prior_ytd).where(~is_annual, ytd)
        ttm = ttm.where(ttm.notna(), _first_year_ttm(
            ytd, first_previous[f"{item}_ytd"], prior_ytd, first_own[f"{item}_ytd"], first_usable, first_no_prior))
        events[f"fundamental_q_{name}"] = three_months.where(~is_annual | events["_full_year"])
        events[f"fundamental_ttm_{name}"] = ttm.where(events["_full_year"])
        events[f"fundamental_q_{name}_yoy"] = _change(events[f"fundamental_q_{name}"], prior_three_months)
    equity = events["fundamental_total_equity"]
    events["fundamental_ttm_roe"] = events["fundamental_ttm_net_income"].div(equity.where(equity.gt(0.0)))
    revenue = events["fundamental_ttm_revenue"]
    events["fundamental_ttm_operating_margin"] = events["fundamental_ttm_operating_profit"].div(
        revenue.where(revenue.ne(0.0))
    )
    for item in BALANCE_ITEMS:
        events[f"fundamental_q_{item.removeprefix('fundamental_')}"] = events[item]
    events["fundamental_q_period_end"] = events["period_end"].dt.strftime("%Y%m%d").astype("float64")
    events["fundamental_q_available"] = 1.0
    fact_columns: list[str] = []
    fact_diagnostics: dict[str, object] | None = None
    if fact_inputs is not None and {"corp_code", "report_nm"} <= set(disclosures.columns):
        # The builder's disclosure list always has these; small lists without report names have no
        # attachment filings to substitute.
        fact_inputs = {
            "filing_versions": pd.concat(
                [annual_filing_versions(disclosures), quarter_filing_versions(disclosures)], ignore_index=True),
            **fact_inputs,
        }
    if fact_inputs is not None:
        events, fact_columns, fact_diagnostics = _attach_quarterly_facts(events, is_annual, fact_inputs)
    krw = events["currency"].eq("KRW")
    for name, is_amount in QUARTERLY_FRAMES.items():
        events[name] = events[name].replace([np.inf, -np.inf], np.nan)
        if is_amount:
            events[name] = events[name].where(krw)

    # Year-to-date consistency (diagnostics only).
    previous_quarter = events["reprt_code"].map(PREVIOUS_QUARTER_CODE).fillna("")
    earlier = _lookup(
        events.assign(_previous_code=previous_quarter),
        events.assign(_previous_code=events["reprt_code"]),
        key="prior_balance_date",
        reference_key="prior_balance_date",
        columns=["fundamental_revenue_ytd", "fundamental_net_income_ytd"],
        extra_by=("_previous_code", "currency"),
    )
    ytd_gaps = {}
    for item in ("fundamental_revenue", "fundamental_net_income"):
        difference = events[f"{item}_ytd"] - earlier[f"{item}_ytd"]
        quarter = events[f"{item}_3m"]
        valid = difference.notna() & quarter.notna()
        gap = (difference - quarter).abs() > YTD_CHECK_TOLERANCE * quarter.abs().clip(lower=1.0)
        ytd_gaps[item] = {"checked": int(valid.sum()), "mismatch": int((valid & gap).sum())}

    used = switched["fundamental_net_income_ytd"].notna()
    diagnostics = {
        "rule": (
            "one event per filing from the day after max(list date, rcept_no date); consolidated "
            "statement first; Q4 = annual - Q3 year-to-date and TTM = year-to-date + previous fiscal "
            "year - previous year's year-to-date, both from filings already active with the same "
            "statement (consolidated TTM: the separate previous year when the comparative matches the "
            "company's earlier filing); non-KRW amounts missing"
        ),
        "events": len(events),
        "events_by_report_code": {str(k): int(v) for k, v in events["reprt_code"].value_counts().sort_index().items()},
        "events_by_statement": {str(k): int(v) for k, v in events["statement"].value_counts().items()},
        "annual_version_events": int(events["source"].eq("annual_xbrl").sum()),
        "annual_reports_added": added_annual_reports,
        "short_fiscal_years": int((~events["_full_year"]).sum()),
        "non_krw_events": int((~krw).sum()),
        "ttm_net_income_events": int(events["fundamental_ttm_net_income"].notna().sum()),
        "statement_switch_events": int(statement_switch.sum()),
        "statement_switch_used": {item: int(switched[f"{item}_ytd"].notna().sum()) for item in FLOW_ITEMS},
        "statement_switch_examples": events.loc[used, ["stock_code", "rcept_no", "statement"]]
        .assign(period_end=events.loc[used, "period_end"].dt.strftime("%Y%m%d")).head(20).to_dict("records"),
        "unit_scale": unit_diagnostics,
        "ytd_consistency": ytd_gaps,
    }
    if fact_diagnostics is not None:
        diagnostics["fact_items"] = {**fact_diagnostics, "columns": fact_columns}
    keep = ["stock_code", "rcept_no", "reprt_code", "statement", "activation_date", "period_end",
            *QUARTERLY_FRAMES, *fact_columns]
    return events[keep].reset_index(drop=True), diagnostics
