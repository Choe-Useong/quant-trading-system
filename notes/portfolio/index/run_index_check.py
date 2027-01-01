"""Run index_check.sql on the exported KR stock tables and compare with an index computed in Python.

The tables come from scripts/kr_stocks/export_kr_query_tables.py. Everything stays in memory (SQLite).
With --quarterly and --company-cap the value index is checked: value_check.sql runs between
sections 6 and 7 of index_check.sql, so the cap and index sections are the same text.
"""
import argparse
import json
import re
import sqlite3
from pathlib import Path

import pandas as pd

COLUMNS = ["date", "stock_code", "name", "market", "market_cap", "total_return_close", "volume", "common_share"]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--daily-dir", required=True, help="Folder with daily_YYYY.parquet")
    p.add_argument("--config", required=True, help="Index config (its excluded_markets are left out)")
    p.add_argument("--end", required=True, help="Last day, e.g. 2026-12-22")
    p.add_argument("--compare", required=True, help="CSV (date in the first column) or parquet (date index) of the Python index")
    p.add_argument("--column", required=True, help="Column of that file")
    p.add_argument("--show", help="Reset day whose first members are printed; default: the last one")
    p.add_argument("--quarterly", help="Value index: fundamentals_quarterly.parquet from the same export")
    p.add_argument("--company-cap", help="Value index: fundamental_company_outstanding_market_cap.parquet of the cache")
    p.add_argument("--weights-out", help="Write the weights table (reset_day, stock_code, weight) to this CSV")
    p.add_argument("--cap", type=float, help="Other weight cap for a comparison index, e.g. 1 for no cap (default 0.15)")
    p.add_argument("--count", type=int, help="Other number of stocks for a comparison index (default 200); the keep band "
                   "moves with it (90%% and 110%%, as 180 and 220 for 200)")
    p.add_argument("--rank-only", action="store_true", help="Comparison index by rank alone: no keep band, no listing-age "
                   "rule, no REIT/infrastructure exclusion (the rules before they were added)")
    p.add_argument("--drop-financial", action="store_true",
                   help="With --weights-out: weights of the comparison index without financial companies "
                        "(the same stocks less those flagged financial 5 trading days before, re-capped at 15%%)")
    args = p.parse_args()
    value = args.quarterly is not None
    if value != (args.company_cap is not None):
        p.error("--quarterly and --company-cap go together")

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE excluded (stock_code TEXT)")
    db.executemany("INSERT INTO excluded VALUES (?)",
                   [(code,) for code in config["universe_spec_template"]["excluded_markets"]])

    files = [f for f in sorted(Path(args.daily_dir).glob("daily_*.parquet")) if f.stem[-4:] <= args.end[:4]]
    kospi = set()    # stocks that were KOSPI common shares at some time; the others can never enter
    for f in files:
        d = pd.read_parquet(f, columns=["stock_code", "market", "common_share"])
        kospi |= set(d.loc[(d["market"].astype(str) == "KOSPI") & d["common_share"].astype(bool), "stock_code"].astype(str))
    for f in files:
        d = pd.read_parquet(f, columns=COLUMNS + (["financial_sector"] if value or args.drop_financial else []))
        d = d[d["stock_code"].astype(str).isin(kospi)]
        d["date"] = pd.to_datetime(d["date"]).dt.strftime("%Y-%m-%d")
        for column in ("stock_code", "name", "market"):
            d[column] = d[column].astype(str)
        d[d["date"] <= args.end].to_sql("daily", db, index=False, if_exists="append")
    db.execute("CREATE INDEX by_stock ON daily (stock_code, date)")
    db.execute("CREATE INDEX by_date ON daily (date)")
    script = Path(__file__).with_name("index_check.sql").read_text(encoding="utf-8")
    if value:
        load_value_inputs(db, args.quarterly, args.company_cap, kospi, args.end)
        head, tail = script.split("\n-- 7.", 1)
        script = head + "\n" + Path(__file__).with_name("value_check.sql").read_text(encoding="utf-8") + "\n-- 7." + tail
    if args.drop_financial:
        if value or not args.weights_out:
            p.error("--drop-financial is for the cap index with --weights-out")
        args.cap = 1.0   # start from plain market-cap weights, cap again after dropping
    if args.count is not None and args.count < 1:
        p.error("--count must be at least 1")
    count = args.count or 200
    if args.count is not None or args.rank_only:
        # these numbers appear only in sections 4 to 6 (checked by the counts): 200 stocks, band 180/220
        assert script.count("pick_no <= 200") == 1 and script.count("180") == 5 and script.count("220") == 3
        low, high = (count, count) if args.rank_only else (round(count * 0.9), round(count * 1.1))
        # one pass, so a new number that contains 180 or 220 (e.g. --count 180) is not replaced again
        script = re.sub(r"pick_no <= 200|180|220", lambda m: {"180": str(low), "220": str(high)}.get(m[0], f"pick_no <= {count}"), script)
    if args.rank_only:
        rule = "WHERE t.rank_all <= 50 OR JULIANDAY(t.selection_day) - JULIANDAY(l.first_day) >= 80;"
        assert script.count(rule) == 1
        script = script.replace(rule, "WHERE 1;")
        db.execute("DELETE FROM excluded")
    if args.cap is not None:
        # the 15% cap is written as 0.15 in section 7 only (4 times); 1 leaves every weight uncapped
        assert script.count("0.15") == 4
        script = script.replace("0.15", repr(float(args.cap)))
    db.executescript(script)
    if args.weights_out and args.drop_financial:
        drop_financial(db).to_csv(args.weights_out, index=False, encoding="utf-8-sig")
    elif args.weights_out:
        pd.read_sql("SELECT reset_day, stock_code, name, weight FROM weights ORDER BY reset_day, size_rank",
                    db).to_csv(args.weights_out, index=False, encoding="utf-8-sig")

    print(pd.read_sql("SELECT * FROM data_check", db).to_string(index=False))
    print(pd.read_sql("SELECT COUNT(*) AS resets, MIN(n) AS fewest_stocks, MAX(n) AS most_stocks, "
                      "MIN(total) AS smallest_sum, MAX(total) AS largest_sum, MAX(largest) AS largest_weight FROM "
                      "(SELECT COUNT(*) AS n, SUM(weight) AS total, MAX(weight) AS largest FROM weights GROUP BY reset_no)",
                      db).to_string(index=False))
    show = args.show or db.execute("SELECT MAX(reset_day) FROM resets").fetchone()[0]
    print(show, "큰 종목 5개")
    print(pd.read_sql("SELECT size_rank, name, ROUND(weight * 100, 2) AS weight_pct FROM weights "
                      "WHERE reset_day = ? ORDER BY size_rank LIMIT 5", db, params=(show,)).to_string(index=False))
    sql = pd.read_sql("SELECT * FROM index_level ORDER BY date", db, index_col="date")["level"]
    frame = pd.read_parquet(args.compare) if args.compare.endswith(".parquet") else pd.read_csv(args.compare, index_col=0)
    python = frame[args.column]
    python.index = pd.to_datetime(python.index).strftime("%Y-%m-%d")
    # Compare on the same days only after checking both sides have every day: a day missing on one side
    # would otherwise drop out of max() silently and the largest gap would look smaller than it is.
    python = python.loc[sql.index[0]:sql.index[-1]]
    sql_only, python_only = sql.index.difference(python.index), python.index.difference(sql.index)
    blank_sql, blank_python = int(sql.isna().sum()), int(python.isna().sum())
    print(f"날짜 SQL {len(sql)}일 · 파이썬 {len(python)}일 · SQL에만 {len(sql_only)} · 파이썬에만 {len(python_only)} · "
          f"빈 값 SQL {blank_sql} · 파이썬 {blank_python}")
    if len(sql_only) or len(python_only) or blank_sql or blank_python:
        print("SQL에만:", list(sql_only[:10]), "파이썬에만:", list(python_only[:10]))
        raise SystemExit("날짜가 맞지 않거나 빈 값이 있어 비교하지 않는다")
    python = python.loc[sql.index]
    print(f"{len(sql)}일  끝값 SQL {sql.iloc[-1]:.4f}  파이썬 {python.iloc[-1]:.4f}  "
          f"하루라도 가장 큰 차이 {(sql / python - 1).abs().max():.2e}")


def drop_financial(db: sqlite3.Connection) -> pd.DataFrame:
    """Weights table without the stocks flagged financial 5 trading days before each reset, capped at 15%."""
    w = pd.read_sql("SELECT reset_day, stock_code, name, weight FROM weights ORDER BY reset_day, size_rank", db)
    days = [r[0] for r in db.execute("SELECT DISTINCT date FROM daily ORDER BY date")]
    flag = pd.read_sql("SELECT date, stock_code, financial_sector FROM daily", db).set_index(["date", "stock_code"])["financial_sector"]
    out = []
    for day, g in w.groupby("reset_day"):
        before = days[days.index(day) - 5]
        keep = g[[flag.get((before, c)) == 0 for c in g["stock_code"]]].copy()   # a missing flag is not kept
        size, at_cap = keep["weight"] / keep["weight"].sum(), pd.Series(False, index=keep.index)
        weight = size
        while (weight > 0.15 + 1e-12).any():   # same cap as section 7 of index_check.sql
            at_cap |= weight >= 0.15 - 1e-12
            rest = size.where(~at_cap, 0.0)
            weight = (rest / rest.sum() * (1.0 - 0.15 * at_cap.sum())).where(~at_cap, 0.15)
        out.append(keep.assign(weight=weight))
    return pd.concat(out)


def load_value_inputs(db: sqlite3.Connection, quarterly_path: str, company_cap_path: str, kospi: set, end: str) -> None:
    q = pd.read_parquet(quarterly_path, columns=["stock_code", "rcept_no", "available_from", "period_end",
                                                 "owners_equity", "ttm_owners_net_income", "used_in_cache"])
    q = q[q["stock_code"].astype(str).isin(kospi) & q["available_from"].notna()].copy()
    for column in ("stock_code", "rcept_no"):
        q[column] = q[column].astype(str)
    for column in ("available_from", "period_end"):
        q[column] = pd.to_datetime(q[column]).dt.strftime("%Y-%m-%d")
    q.to_sql("quarterly", db, index=False)
    db.execute("CREATE INDEX quarterly_by_stock ON quarterly (stock_code, available_from)")
    cap = pd.read_parquet(company_cap_path)
    cap = cap.loc[:end, [c for c in cap.columns if c in kospi]]
    cap.index = pd.to_datetime(cap.index).strftime("%Y-%m-%d")
    long = cap.rename_axis("date").reset_index().melt(id_vars="date", var_name="stock_code", value_name="company_cap")
    long.dropna(subset=["company_cap"]).to_sql("company_cap", db, index=False)
    db.execute("CREATE INDEX company_cap_by_stock ON company_cap (stock_code, date)")


if __name__ == "__main__":
    main()
