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
statement type that were already active, so no later information enters an event.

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

from typing import Any

import numpy as np
import pandas as pd

from scripts.kr_stocks.dart_xbrl import (
    ANNUAL_REPORT_CODE,
    HALF_REPORT_CODE,
    Q1_REPORT_CODE,
    Q3_REPORT_CODE,
    filing_unit_factor,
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
        attach_filing_facts,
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
    foreign = events["currency"].ne("KRW").to_numpy()
    year_to_date, diagnostics, extra = attach_filing_facts(
        key,
        reference,
        facts,
        items,
        flow_mask=(is_annual & ~events["_full_year"]).to_numpy(),
        foreign=foreign,
        split_rows=fact_inputs.get("split_rows"),
        prior_xbrl_rows=fact_inputs.get("prior_xbrl_rows"),
        calc_pairs=fact_inputs.get("calc_pairs"),
        equity_split_rows=fact_inputs.get("equity_split_rows"),
    )
    tags = sorted(fact_tags_needed(items))
    three_months, _ = source_values(key, facts[facts["tag"].isin(tags)], tags, "value_3m", source=extra["source"])
    three_months = three_months.div(extra["factor"], axis=0)
    three_months.loc[foreign] = np.nan
    # The filing's comparative year-to-date: same source, unit factor and rules (owners split and
    # no-NCI checks run again on the comparative column).
    prior_year_to_date, prior_diagnostics, _ = attach_filing_facts(
        key,
        reference,
        facts,
        items,
        flow_mask=(is_annual & ~events["_full_year"]).to_numpy(),
        foreign=foreign,
        split_rows=fact_inputs.get("split_rows_prior"),
        prior_xbrl_rows=fact_inputs.get("prior_xbrl_rows_prior"),
        calc_pairs=fact_inputs.get("calc_pairs_prior"),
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
    previous_year = _lookup(
        events, events[is_annual & events["_full_year"]], key="prior_balance_date", columns=columns,
        extra_by=("currency",),
    )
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
        ttm = ttm.where(events["_full_year"])
        out[f"{FACT_COLUMN_PREFIX}q_{name}"] = quarter
        out[f"{FACT_COLUMN_PREFIX}ttm_{name}"] = ttm
        counts[name] = {
            "year_to_date": int(values.notna().sum()),
            "q": int(quarter.notna().sum()),
            "q_from_own_3m": int((~is_annual & own.notna()).sum()),
            "q_from_previous_quarter": int((~is_annual & ~is_first & own.isna() & quarter.notna()).sum()),
            "q4_from_annual": int((is_annual & quarter.notna()).sum()),
            "ttm": int(ttm.notna().sum()),
        }
    events = events.drop(columns=columns).assign(**{
        column: series.replace([np.inf, -np.inf], np.nan) for column, series in out.items()
    })
    return events, list(out), {**diagnostics, "quarterly": counts, "comparative": prior_diagnostics}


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
    balance item: its comparative is not used, so no prior rows are needed); adds the fact columns listed in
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

    diagnostics = {
        "rule": (
            "one event per filing from the day after max(list date, rcept_no date); consolidated "
            "statement first; Q4 = annual - Q3 year-to-date and TTM = year-to-date + previous fiscal "
            "year - previous year's year-to-date, both from filings already active with the same "
            "statement; non-KRW amounts missing"
        ),
        "events": len(events),
        "events_by_report_code": {str(k): int(v) for k, v in events["reprt_code"].value_counts().sort_index().items()},
        "events_by_statement": {str(k): int(v) for k, v in events["statement"].value_counts().items()},
        "annual_version_events": int(events["source"].eq("annual_xbrl").sum()),
        "annual_reports_added": added_annual_reports,
        "short_fiscal_years": int((~events["_full_year"]).sum()),
        "non_krw_events": int((~krw).sum()),
        "ttm_net_income_events": int(events["fundamental_ttm_net_income"].notna().sum()),
        "unit_scale": unit_diagnostics,
        "ytd_consistency": ytd_gaps,
    }
    if fact_diagnostics is not None:
        diagnostics["fact_items"] = {**fact_diagnostics, "columns": fact_columns}
    keep = ["stock_code", "rcept_no", "reprt_code", "statement", "activation_date", "period_end",
            *QUARTERLY_FRAMES, *fact_columns]
    return events[keep].reset_index(drop=True), diagnostics
