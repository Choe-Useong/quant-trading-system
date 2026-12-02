from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import build_factor_returns_v2 as factors


def base_config(**extra):
    config = {
        "source_cache_dir": "unused",
        "return_column": "total_return_price",
        "weighting": "market_cap",
        "weight_feature": "cap",
        "universe_feature": "universe",
        "signal_lag_bars": 1,
        "min_portfolio_stocks": 1,
        "portfolio_returns": "buy_and_hold",
        "size": {"feature": "cap", "breakpoints": [0.5]},
        "sorts": {"bm": {"feature": "bm", "breakpoints": [0.3, 0.7], "exclude_at_or_below": 0.0}},
        "factors": [{"name": "SMB", "kind": "small_minus_big", "sort": "bm"},
                    {"name": "HML", "kind": "high_minus_low", "sort": "bm"}],
        "feature_spec": [],
    }
    config.update(extra)
    return factors.validate_config(config)


class FactorBuildingBlocksTest(unittest.TestCase):
    """Hand-calculated checks of the factor return building blocks."""

    def test_formation_dates_are_the_last_trading_day_of_each_month(self):
        calendar = pd.DatetimeIndex(["2026-01-29", "2026-01-30", "2026-02-02", "2026-02-27", "2026-03-02"])
        self.assertEqual(list(factors.rebalance_dates(calendar)),
                         [pd.Timestamp("2026-01-30"), pd.Timestamp("2026-02-27"), pd.Timestamp("2026-03-02")])
        # lag 1 needs one earlier row; the last date has no holding day and is dropped
        self.assertEqual(factors.formation_rows_for(calendar, {"signal_lag_bars": 1}), [1, 3])

    def test_buckets_use_interpolated_quantiles_and_ties_go_down(self):
        values = np.arange(1.0, 11.0)
        valid = np.ones(10, dtype=bool)
        valid[4] = False                      # 5 is left out: quantiles of 1,2,3,4,6,...,10
        buckets, breaks = factors.assign_buckets(values, valid, [0.3, 0.7])
        np.testing.assert_allclose(breaks, [3.4, 7.6])   # np.quantile of the nine valid values
        self.assertEqual(buckets.tolist(), [1, 1, 1, 2, 0, 2, 2, 3, 3, 3])
        _, median = factors.assign_buckets(np.array([1.0, 2.0, 3.0, 4.0]), np.ones(4, bool), [0.5])
        self.assertEqual(factors.assign_buckets(np.array([1.0, 2.5, 3.0]), np.ones(3, bool), [0.5])[0].tolist(),
                         [1, 1, 2])  # 2.5 equals the median: lower bucket
        np.testing.assert_allclose(median, [2.5])

    def test_portfolios_are_size_by_characteristic_and_cap_weighted(self):
        config = base_config()
        cap = np.array([1.0, 2.0, 3.0, 4.0, 10.0, 20.0, 30.0, 40.0, 5.0])
        bm = np.array([0.1, 0.5, 0.9, -1.0, 0.2, 0.4, 0.8, 1.2, np.nan])
        universe = np.array([True] * 8 + [False])
        portfolios, info = factors.form_portfolios(universe=universe, size=cap, weight=cap,
                                                   characteristics={"bm": bm}, config=config)
        # size median of the 8 eligible caps = 7 -> small 0-3, big 4-7; stock 3 (B/M <= 0) and 8 (out) excluded
        self.assertEqual(info["size_breakpoints"], [7.0])
        self.assertEqual(info["bm_valid"], 7)
        names = {name: (cols.tolist(), np.round(weights, 6).tolist()) for name, (cols, weights) in portfolios.items()}
        # sorted B/M 0.1 0.2 0.4 0.5 0.8 0.9 1.2: q30 at 1.8 -> 0.36, q70 at 4.2 -> 0.82
        np.testing.assert_allclose(info["bm_breakpoints"], [0.36, 0.82])
        self.assertEqual(names["bm_S1"], ([0], [1.0]))
        self.assertEqual(names["bm_S2"], ([1], [1.0]))
        self.assertEqual(names["bm_S3"], ([2], [1.0]))
        self.assertEqual(names["bm_B1"], ([4], [1.0]))
        self.assertEqual(names["bm_B2"], ([5, 6], [0.4, 0.6]))   # caps 20 and 30
        self.assertEqual(names["bm_B3"], ([7], [1.0]))
        self.assertEqual(names["MARKET"][0], list(range(8)))
        np.testing.assert_allclose(portfolios["MARKET"][1], cap[:8] / cap[:8].sum())

    def test_low_coverage_sort_forms_no_portfolios(self):
        config = base_config(sorts={"bm": {"feature": "bm", "breakpoints": [0.5], "min_valid_fraction": 0.5}})
        bm = np.array([1.0, np.nan, np.nan, np.nan])
        portfolios, info = factors.form_portfolios(universe=np.ones(4, bool), size=np.array([1.0, 2, 3, 4]),
                                                   weight=None, characteristics={"bm": bm}, config=config)
        self.assertEqual(info["bm_coverage"], 0.25)
        self.assertTrue(all(len(cols) == 0 for name, (cols, _) in portfolios.items() if name.startswith("bm_")))
        self.assertEqual(len(portfolios["MARKET"][0]), 4)

    def test_buy_and_hold_drifts_and_keeps_an_ended_price_as_cash(self):
        prices = np.array([[100.0, 50.0], [110.0, 50.0], [121.0, 40.0], [121.0, 40.0]])  # B delisted after row 2
        returns = factors.holding_returns(prices, 0, 3, np.array([0, 1]), np.array([0.5, 0.5]))
        # values 1.0 -> 1.05 -> 0.5*1.21 + 0.5*0.8 = 1.005 -> unchanged
        np.testing.assert_allclose(returns, [0.05, 1.005 / 1.05 - 1, 0.0])

    def test_factor_combinations(self):
        legs = {f"bm_{s}{b}": np.array([10.0 * (s == "S") + b]) for s in "SB" for b in (1, 2, 3)}
        np.testing.assert_allclose(factors.combine_factor("small_minus_big", "bm", legs, 2, 3), [10.0])
        np.testing.assert_allclose(factors.combine_factor("high_minus_low", "bm", legs, 2, 3), [2.0])
        np.testing.assert_allclose(factors.combine_factor("low_minus_high", "bm", legs, 2, 3), [-2.0])
        self.assertEqual(factors.factor_legs("high_minus_low", "bm", 2, 3), ["bm_S1", "bm_S3", "bm_B1", "bm_B3"])

    def test_config_errors(self):
        with self.assertRaisesRegex(ValueError, "portfolio_returns"):
            base_config(portfolio_returns="other")
        with self.assertRaisesRegex(ValueError, "increasing breakpoints"):
            base_config(size={"feature": "cap", "breakpoints": [0.7, 0.3]})
        with self.assertRaisesRegex(ValueError, "unknown sort"):
            base_config(factors=[{"name": "X", "kind": "high_minus_low", "sort": "none"}])
        with self.assertRaisesRegex(ValueError, "not MKT"):
            base_config(factors=[{"name": "MKT", "kind": "high_minus_low", "sort": "bm"}])


def scenario(days=None):
    """Four stocks over two formations. a,b small; c,d big; B/M: a,c low; b,d high (breakpoint 0.5)."""
    days = days if days is not None else pd.DatetimeIndex(
        ["2026-01-29", "2026-01-30", "2026-02-02", "2026-02-03", "2026-02-27", "2026-03-02", "2026-03-03"])
    cols = ["a", "b", "c", "d"]
    prices = pd.DataFrame({
        "a": [10.0, 10.0, 11.0, 12.1, 12.1, 12.1, 13.31],
        "b": [10.0, 10.0, 9.0, 9.0, 9.0, 9.9, 9.9],
        "c": [10.0, 10.0, 10.0, 10.5, 10.5, 10.5, 10.5],
        "d": [10.0, 10.0, 10.0, 10.0, 10.0, 11.0, 11.0],
    }, index=days)
    frames = {
        "universe": pd.DataFrame(1.0, index=days, columns=cols),
        "cap": pd.DataFrame({"a": 1.0, "b": 3.0, "c": 10.0, "d": 30.0}, index=days),
        "bm": pd.DataFrame({"a": 0.2, "b": 0.9, "c": 0.3, "d": 0.8}, index=days),
    }
    return prices, frames


class FactorReturnsBuildTest(unittest.TestCase):
    def config(self, **extra):
        return base_config(sorts={"bm": {"feature": "bm", "breakpoints": [0.5]}}, **extra)

    def test_hand_calculated_factor_returns_with_signal_lag(self):
        prices, frames = scenario()
        rf = pd.Series(0.001, index=prices.index)
        out, legs, formation, members = factors.build_factor_returns(
            prices=prices, frames=frames, config=self.config(), risk_free=rf)
        self.assertEqual(list(formation["formation_date"]), [pd.Timestamp("2026-01-30"), pd.Timestamp("2026-02-27")])
        self.assertEqual(list(formation["signal_date"]), [pd.Timestamp("2026-01-29"), pd.Timestamp("2026-02-03")])
        # Day 2026-02-02: a +10%, b -10%, c 0, d 0. Legs: S1=a, S2=b, B1=c, B2=d.
        day = pd.Timestamp("2026-02-02")
        self.assertAlmostEqual(out.loc[day, "SMB"], (0.10 - 0.10) / 2 - 0.0)
        self.assertAlmostEqual(out.loc[day, "HML"], (-0.10 + 0.0) / 2 - (0.10 + 0.0) / 2)
        market = (1 * 0.10 + 3 * -0.10) / 44
        self.assertAlmostEqual(legs.loc[day, "MARKET"], market)
        self.assertAlmostEqual(out.loc[day, "MKT"], market - 0.001)
        self.assertAlmostEqual(out.loc[day, "RF"], 0.001)
        # 2026-03-02 is in the second period: b +10%, d +10%
        day = pd.Timestamp("2026-03-02")
        self.assertAlmostEqual(out.loc[day, "HML"], (0.10 + 0.10) / 2 - 0.0)
        self.assertEqual(out.index[0], pd.Timestamp("2026-02-02"))

    def test_values_on_the_formation_day_itself_are_not_used(self):
        prices, frames = scenario()
        base, *_ = factors.build_factor_returns(prices=prices, frames=frames, config=self.config())
        changed = {name: frame.copy() for name, frame in frames.items()}
        changed["bm"].loc[pd.Timestamp("2026-01-30"), :] = [0.9, 0.2, 0.8, 0.3]   # formation day: ignored
        same, *_ = factors.build_factor_returns(prices=prices, frames=changed, config=self.config())
        pd.testing.assert_frame_equal(base, same)
        changed["bm"].loc[pd.Timestamp("2026-01-29"), :] = [0.9, 0.2, 0.8, 0.3]   # signal day: used
        moved, *_ = factors.build_factor_returns(prices=prices, frames=changed, config=self.config())
        self.assertAlmostEqual(moved.loc[pd.Timestamp("2026-02-02"), "HML"],
                               -base.loc[pd.Timestamp("2026-02-02"), "HML"])

    def test_later_rows_do_not_change_earlier_factor_returns(self):
        prices, frames = scenario()
        full, *_ = factors.build_factor_returns(prices=prices, frames=frames, config=self.config())
        cut = prices.index[:4]
        short, *_ = factors.build_factor_returns(
            prices=prices.loc[cut], frames={k: v.loc[cut] for k, v in frames.items()}, config=self.config())
        pd.testing.assert_frame_equal(short, full.loc[short.index])

    def test_too_few_stocks_leave_the_factor_empty(self):
        prices, frames = scenario()
        out, *_ = factors.build_factor_returns(prices=prices, frames=frames, config=self.config(min_portfolio_stocks=2))
        self.assertTrue(out[["SMB", "HML"]].isna().all().all())
        self.assertTrue(out["MKT"].notna().all())


class FactorEngineModeTest(unittest.TestCase):
    """portfolio_returns v2_engine against hand calculation and against buy_and_hold."""

    def run_mode(self, prices, frames, volume, mode):
        config = base_config(sorts={"bm": {"feature": "bm", "breakpoints": [0.5]}}, portfolio_returns=mode,
                             execution_volume_column="candle_acc_trade_volume")
        with tempfile.TemporaryDirectory() as folder:
            volume.to_parquet(Path(folder) / "candle_acc_trade_volume.parquet")
            prices.to_parquet(Path(folder) / "total_return_price.parquet")
            return factors.build_factor_returns(prices=prices, frames=frames, config=config, cache_dir=Path(folder))

    def test_engine_equals_buy_and_hold_when_everything_trades(self):
        prices, frames = scenario()
        volume = pd.DataFrame(100.0, index=prices.index, columns=prices.columns)
        engine = self.run_mode(prices, frames, volume, "v2_engine")
        hold = self.run_mode(prices, frames, volume, "buy_and_hold")
        pd.testing.assert_frame_equal(engine[1], hold[1], check_exact=False, atol=1e-12)
        pd.testing.assert_frame_equal(engine[0], hold[0], check_exact=False, atol=1e-12)

    def test_engine_waits_while_a_stock_does_not_trade(self):
        prices, frames = scenario()
        volume = pd.DataFrame(100.0, index=prices.index, columns=prices.columns)
        volume.loc[pd.Timestamp("2026-01-30"), "a"] = 0.0      # a cannot be bought at the first formation
        engine_legs = self.run_mode(prices, frames, volume, "v2_engine")[1]
        hold_legs = self.run_mode(prices, frames, volume, "buy_and_hold")[1]
        day = pd.Timestamp("2026-02-02")
        # MARKET: a (1/44 of target) stays cash on 02-02 and is bought at that close.
        self.assertAlmostEqual(engine_legs.loc[day, "MARKET"], 3 / 44 * -0.10)
        self.assertAlmostEqual(hold_legs.loc[day, "MARKET"], (1 * 0.10 + 3 * -0.10) / 44)
        self.assertAlmostEqual(engine_legs.loc[day, "bm_S1"], 0.0)   # the a-only leg holds cash that day


class FactorCacheBuildTest(unittest.TestCase):
    def test_main_writes_factor_files_from_a_cache(self):
        prices, _ = scenario()
        days = prices.index
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "cache"
            cache.mkdir()
            prices.to_parquet(cache / "total_return_price.parquet")
            prices.to_parquet(cache / "trade_price.parquet")
            pd.DataFrame({"a": 1.0, "b": 3.0, "c": 10.0, "d": 30.0}, index=days).to_parquet(cache / "market_cap.parquet")
            pd.DataFrame({"a": 0.2, "b": 2.7, "c": 3.0, "d": 24.0}, index=days).to_parquet(
                cache / "fundamental_total_equity.parquet")
            pd.DataFrame(100.0, index=days, columns=prices.columns).to_parquet(cache / "candle_acc_trade_volume.parquet")
            pd.DataFrame({"KOSPI_TR": np.linspace(100, 106, len(days))}, index=days).to_parquet(cache / "index_price.parquet")
            config = {
                "source_cache_dir": str(cache), "out_dir": str(Path(folder) / "out"),
                "return_column": "total_return_price", "weighting": "market_cap", "weight_feature": "cap",
                "universe_feature": "universe", "portfolio_returns": "v2_engine",
                "execution_volume_column": "candle_acc_trade_volume", "risk_free_rate": {"annual_pct": 0.0},
                "compare_index": {"frame": "index_price", "column": "KOSPI_TR"},
                "size": {"feature": "cap", "breakpoints": [0.5]},
                "sorts": {"bm": {"feature": "bm", "breakpoints": [0.5], "exclude_at_or_below": 0.0}},
                "factors": [{"name": "HML", "kind": "high_minus_low", "sort": "bm"}],
                "feature_spec": [
                    {"source": "market_cap", "steps": [], "column_name": "cap"},
                    {"source": "candle_acc_trade_volume", "steps": [], "column_name": "volume"},
                    {"compare": {"left_feature": "volume", "operator": "gt", "right_value": 0.0}, "column_name": "universe"},
                    {"source": "custom:fundamental_total_equity",
                     "steps": [{"kind": "ratio_to_reference", "params": {"reference": "cap"}}], "column_name": "bm"},
                ],
            }
            path = Path(folder) / "factors.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with unittest.mock.patch("sys.argv", ["build", "--config-json", str(path)]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(factors.main(), 0)
            out = Path(folder) / "out"
            frame = pd.read_csv(out / "factor_returns_daily.csv", index_col=0, parse_dates=True)
            self.assertEqual(list(frame.columns), ["MKT", "HML", "RF"])
            # B/M = equity / cap: a 0.2, b 0.9, c 0.3, d 0.8 -> same portfolios as the hand-calculated scenario
            self.assertAlmostEqual(frame.loc[pd.Timestamp("2026-02-02"), "HML"], -0.10)
            report = json.loads((out / "factor_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["portfolio_returns"], "v2_engine")
            self.assertEqual(report["market_vs_index"]["index"], "index_price:KOSPI_TR")
            self.assertTrue((out / "portfolio_members.parquet").exists())


class FactorRegressionTest(unittest.TestCase):
    """vectorbt_spec.factor_regression (scripts/run_vectorbt.compute_factor_regression_stats)."""

    def setUp(self):
        from scripts import run_vectorbt

        self.stats = run_vectorbt.compute_factor_regression_stats
        self.ols = run_vectorbt.newey_west_ols
        self.folder = tempfile.TemporaryDirectory()
        rng = np.random.default_rng(7)
        self.days = pd.bdate_range("2019-01-01", "2023-12-29")
        self.factors = pd.DataFrame({
            "MKT": rng.normal(0.0004, 0.01, len(self.days)),
            "SMB": rng.normal(0.0, 0.005, len(self.days)),
            "RF": 0.0001,
        }, index=self.days)
        self.path = Path(self.folder.name) / "factors.csv"
        self.factors.to_csv(self.path)
        self.noise = rng.normal(0.0, 0.002, len(self.days))

    def tearDown(self):
        self.folder.cleanup()

    def equity(self, daily_returns: pd.Series) -> pd.Series:
        start = pd.Series([100.0], index=[daily_returns.index[0] - pd.Timedelta(days=1)])
        return pd.concat([start, 100.0 * (1.0 + daily_returns).cumprod()])

    def spec(self, **extra):
        return {"file": str(self.path), "columns": ["MKT", "SMB"], **extra}

    def test_daily_regression_recovers_alpha_and_loadings(self):
        returns = self.factors["RF"] + 0.0002 + 1.3 * self.factors["MKT"] - 0.4 * self.factors["SMB"]
        out = self.stats(self.equity(returns), self.spec(frequency="D"), 252)
        self.assertAlmostEqual(out["Factor Alpha [%]"], 0.0002 * 252 * 100, places=8)
        self.assertAlmostEqual(out["Factor Beta MKT"], 1.3, places=10)
        self.assertAlmostEqual(out["Factor Beta SMB"], -0.4, places=10)
        self.assertAlmostEqual(out["Factor R2"], 1.0, places=10)
        self.assertEqual(out["Factor Regression Observations"], len(self.days))
        self.assertEqual((out["Factor Regression Start"], out["Factor Model"]), ("2019-01-01", "MKT+SMB"))

    def test_monthly_regression_matches_an_independent_calculation(self):
        returns = self.factors["RF"] + 0.0003 + 0.9 * self.factors["MKT"] + 0.5 * self.factors["SMB"] + self.noise
        out = self.stats(self.equity(returns), self.spec(), 252)
        # independent: month-end compounding with resample, then OLS with HAC standard errors
        monthly = (1.0 + pd.concat([returns.rename("s"), self.factors], axis=1)).resample("ME").prod() - 1.0
        y = (monthly["s"] - monthly["RF"]).to_numpy()
        x = np.column_stack([np.ones(len(monthly)), monthly[["MKT", "SMB"]].to_numpy()])
        lags = int(np.floor(4 * (len(monthly) / 100) ** (2 / 9)))
        self.assertEqual((out["Factor Regression Observations"], out["Factor Newey-West Lags"]), (60, lags))
        beta = np.linalg.lstsq(x, y, rcond=None)[0]
        self.assertAlmostEqual(out["Factor Alpha [%]"], beta[0] * 12 * 100, places=10)
        self.assertAlmostEqual(out["Factor Beta SMB"], beta[2], places=10)
        try:
            import statsmodels.api as sm
        except ImportError:  # pragma: no cover - statsmodels comes with arch here
            self.skipTest("statsmodels not installed")
        fit = sm.OLS(y, x).fit(cov_type="HAC", cov_kwds={"maxlags": lags})
        self.assertAlmostEqual(out["Factor Alpha t"], fit.tvalues[0], places=8)
        self.assertAlmostEqual(out["Factor t MKT"], fit.tvalues[1], places=8)
        self.assertAlmostEqual(out["Factor t SMB"], fit.tvalues[2], places=8)
        self.assertAlmostEqual(out["Factor R2"], fit.rsquared, places=10)
        self.assertAlmostEqual(out["Factor Adj R2"], fit.rsquared_adj, places=10)

    def test_only_overlapping_dates_are_used_and_short_samples_are_reported(self):
        returns = self.factors["RF"] + 0.5 * self.factors["MKT"]
        short = self.equity(returns.loc["2023-01-01":])
        out = self.stats(short, self.spec(), 252)
        self.assertEqual(out["Factor Regression Status"], "insufficient_observations")
        self.assertEqual(out["Factor Regression Observations"], 12)
        self.assertTrue(np.isnan(out["Factor Alpha [%]"]))
        aware = self.equity(returns)
        aware.index = aware.index.tz_localize("UTC")
        self.assertEqual(self.stats(aware, self.spec(), 252)["Factor Regression Status"], "ok")
        self.assertTrue(self.stats(self.equity(returns), None, 252).empty)

    def test_invalid_specs_are_rejected(self):
        equity = self.equity(self.factors["RF"])
        for bad, message in [({"file": str(self.path)}, "needs file and columns"),
                             (self.spec(extra=1), "accepts only"),
                             (self.spec(columns=["MKT", "RF"]), "other than RF"),
                             (self.spec(frequency="Q"), "frequency"),
                             (self.spec(columns=["HML"]), "lacks columns"),
                             (self.spec(timing="other"), "timing must be one of"),
                             (self.spec(timing="treynor_mazuy", timing_column="UMD"), "timing_column among"),
                             (self.spec(timing_column="MKT"), "needs timing")]:
            with self.assertRaisesRegex(ValueError, message):
                self.stats(equity, bad, 252)

    def test_henriksson_merton_recovers_up_and_down_market_loadings(self):
        market, smb = self.factors["MKT"], self.factors["SMB"]
        returns = self.factors["RF"] + 0.0001 + 0.6 * market + 0.5 * market.clip(lower=0.0) - 0.3 * smb
        spec = self.spec(frequency="D", timing="henriksson_merton")
        out = self.stats(self.equity(returns), spec, 252)
        self.assertAlmostEqual(out["Factor Timing Gamma"], 0.5, places=10)
        self.assertAlmostEqual(out["Factor Timing Down Beta"], 0.6, places=10)
        self.assertAlmostEqual(out["Factor Timing Up Beta"], 1.1, places=10)
        self.assertAlmostEqual(out["Factor Timing Alpha [%]"], 0.0001 * 252 * 100, places=8)
        self.assertAlmostEqual(out["Factor Timing Contribution [%]"], 0.5 * market.clip(lower=0).mean() * 252 * 100,
                               places=8)
        self.assertAlmostEqual(out["Factor Timing R2"], 1.0, places=10)
        plain = self.stats(self.equity(returns), self.spec(frequency="D"), 252)
        pd.testing.assert_series_equal(out[plain.index], plain)   # the plain model's columns do not change

    def test_treynor_mazuy_recovers_the_squared_market_loading(self):
        market = self.factors["MKT"]
        returns = self.factors["RF"] + 0.9 * market + 3.0 * market ** 2
        out = self.stats(self.equity(returns), self.spec(frequency="D", timing="treynor_mazuy"), 252)
        self.assertAlmostEqual(out["Factor Timing Gamma"], 3.0, places=8)
        self.assertAlmostEqual(out["Factor Timing Alpha [%]"], 0.0, places=8)
        self.assertNotIn("Factor Timing Up Beta", out.index)
        self.assertEqual(out["Factor Timing Model"], "treynor_mazuy")

    def test_monthly_timing_t_values_match_an_independent_calculation(self):
        market = self.factors["MKT"]
        returns = self.factors["RF"] + 0.7 * market + 0.4 * market.clip(lower=0.0) + self.noise
        out = self.stats(self.equity(returns), self.spec(timing="henriksson_merton"), 252)
        try:
            import statsmodels.api as sm
        except ImportError:  # pragma: no cover
            self.skipTest("statsmodels not installed")
        monthly = (1.0 + pd.concat([returns.rename("s"), self.factors], axis=1)).resample("ME").prod() - 1.0
        x = np.column_stack([np.ones(len(monthly)), monthly[["MKT", "SMB"]].to_numpy(), monthly["MKT"].clip(lower=0)])
        fit = sm.OLS((monthly["s"] - monthly["RF"]).to_numpy(), x).fit(
            cov_type="HAC", cov_kwds={"maxlags": out["Factor Newey-West Lags"]})
        self.assertAlmostEqual(out["Factor Timing Gamma"], fit.params[3], places=10)
        self.assertAlmostEqual(out["Factor Timing Gamma t"], fit.tvalues[3], places=8)
        self.assertAlmostEqual(out["Factor Timing Alpha t"], fit.tvalues[0], places=8)


if __name__ == "__main__":
    unittest.main()
