"""Rules of notes/portfolio/index/run_halt_check.py on small hand-checked price tables.

The published index levels come from this code, so each rule of methodology section 6 is pinned here:
trading, the halt deferral, a price that ends, the cash cut (and the --spread comparison), spin-offs and
split-mergers (also with an order waiting during the halt), mergers (also with the acquirer listed later),
weights for a merged-away stock and the emergency cut.
"""
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "notes" / "portfolio" / "index"))
import run_halt_check as H  # noqa: E402

NAN = np.nan


def table(prices: dict, halted: tuple = ()):
    """Price and volume frames; volume is 1 where a price exists, 0 on the (stock, day) pairs in halted."""
    days = pd.bdate_range("2024-01-01", periods=len(next(iter(prices.values()))))
    price = pd.DataFrame(prices, index=days, dtype=float)
    volume = price.notna().astype(float)
    for code, t in halted:
        volume.iloc[t, price.columns.get_loc(code)] = 0.0
    return price, volume


class TradingTests(unittest.TestCase):
    def test_plain_rebalance(self):
        price, volume = table({"A": [10, 20, 20], "B": [10, 10, 10]})
        level, cuts = H.simulate(price, volume, {0: {0: 0.5, 1: 0.5}}, defer=True)
        self.assertEqual(level.round(9).tolist(), [1000.0, 1500.0, 1500.0])
        self.assertEqual(cuts, [])

    def test_halted_order_waits_for_the_next_trading_day(self):
        # A has a price but no volume on the rebalance day: bought on day 1 at 20 instead of day 0 at 10
        price, volume = table({"A": [10, 20, 20], "B": [10, 10, 10]}, halted=(("A", 0),))
        deferred = H.simulate(price, volume, {0: {0: 0.5, 1: 0.5}}, defer=True)[0]
        at_once = H.simulate(price, volume, {0: {0: 0.5, 1: 0.5}}, defer=False)[0]
        self.assertEqual(deferred.round(9).tolist(), [1000.0, 1000.0, 1000.0])
        self.assertEqual(at_once.round(9).tolist(), [1000.0, 1500.0, 1500.0])

    def test_a_newer_rebalance_replaces_a_waiting_order(self):
        # A is halted on days 0 and 1; the day-1 order (A 0) replaces the day-0 one, so A is never bought
        price, volume = table({"A": [10, 10, 40], "B": [10, 10, 10]}, halted=(("A", 0), ("A", 1)))
        level = H.simulate(price, volume, {0: {0: 0.5, 1: 0.5}, 1: {0: 0.0, 1: 1.0}}, defer=True)[0]
        self.assertEqual(level.round(9).tolist(), [1000.0, 1000.0, 1000.0])

    def test_stock_whose_price_ends_is_sold_at_its_last_price(self):
        price, volume = table({"A": [10, 12, NAN, NAN], "B": [10, 10, 10, 20]})
        level = H.simulate(price, volume, {0: {0: 0.5, 1: 0.5}, 3: {0: 0.5, 1: 0.5}}, defer=True)[0]
        # day 2: A sold at 12 (600 cash); day 3: A's weight is dropped (no price), B stays 50 units, worth 1000
        self.assertEqual(level.round(9).tolist(), [1000.0, 1100.0, 1100.0, 1600.0])

    def test_buys_are_cut_to_the_cash_left_smallest_first(self):
        # A is halted on the day-1 rebalance and cannot be sold; B sells 50, D (50) is bought, C (150) gets nothing
        price, volume = table({"A": [10, 10], "B": [10, 10], "C": [10, 10], "D": [10, 10]}, halted=(("A", 1),))
        requests = {0: {0: 0.5, 1: 0.5}, 1: {0: 0.0, 1: 0.45, 2: 0.15, 3: 0.05}}
        level, cuts = H.simulate(price, volume, requests, defer=True)
        self.assertEqual(len(cuts), 1)
        self.assertEqual(cuts[0][1], "C")
        self.assertAlmostEqual(cuts[0][2], 0.15)
        self.assertAlmostEqual(level.iloc[-1], 1000.0)

    def test_spread_shares_the_shortfall_over_all_buys(self):
        # same day-1 rebalance as above; D gets 12.5 and C 37.5 instead of 50 and 0; on day 2 C doubles
        price, volume = table({"A": [10, 10, 10], "B": [10, 10, 10], "C": [10, 10, 20], "D": [10, 10, 10]},
                              halted=(("A", 1),))
        requests = {0: {0: 0.5, 1: 0.5}, 1: {0: 0.0, 1: 0.45, 2: 0.15, 3: 0.05}}
        spread, cuts = H.simulate(price, volume, requests, defer=True, spread=True)
        smallest_first = H.simulate(price, volume, requests, defer=True)[0]
        self.assertEqual(cuts, [])
        self.assertAlmostEqual(spread.iloc[-1], 1037.5)
        self.assertAlmostEqual(smallest_first.iloc[-1], 1000.0)


class EventTests(unittest.TestCase):
    def test_spin_off_keeps_the_parent_and_the_new_shares(self):
        price, volume = table({"A": [10, 10, 6, 6], "C": [NAN, NAN, 8, 16]})
        events = {2: [(0, 1, [(0, 0.6), (1, 0.4)])]}   # per old share: 0.6 of its value in A, 0.4 in C
        level = H.simulate(price, volume, {0: {0: 1.0}}, defer=True, events=events)[0]
        plain = H.simulate(price, volume, {0: {0: 1.0}}, defer=True)[0]
        self.assertEqual(level.round(9).tolist(), [1000.0, 1000.0, 1000.0, 1400.0])
        self.assertEqual(plain.round(9).tolist(), [1000.0, 1000.0, 600.0, 600.0])

    def test_order_waiting_during_a_split_halt_applies_to_the_remaining_part(self):
        # A is halted on the day-1 rebalance (target 0.5, B sells to 0.3). On relisting A keeps 0.6 of its value,
        # so the waiting 0.5 becomes 0.3: A is already there and the 200 cash stays. Without it A would buy 200 more.
        price, volume = table({"A": [10, 10, 6, 12], "B": [10] * 4, "C": [NAN, NAN, 8, 8]}, halted=(("A", 1),))
        events = {2: [(0, 1, [(0, 0.6), (2, 0.4)])]}
        level = H.simulate(price, volume, {0: {0: 0.5, 1: 0.5}, 1: {0: 0.5, 1: 0.3}}, defer=True, events=events)[0]
        self.assertAlmostEqual(level.iloc[2], 1000.0)
        self.assertAlmostEqual(level.iloc[3], 1300.0)   # A 50 * 12 + C 25 * 8 + B 300 + cash 200

    def test_split_merger_shares_in_a_held_stock_are_added_to_its_waiting_order(self):
        # A gives 0.3 of its value as B shares (B is already held and its day-1 order waits for a halt).
        # The waiting 0.5 for B grows by the received 150 to 0.65, so the received B shares are not sold.
        price, volume = table({"A": [10, 10, 7, 7], "B": [10, 10, 10, 20]}, halted=(("B", 1),))
        events = {2: [(0, 1, [(0, 0.7), (1, 0.3)])]}
        level = H.simulate(price, volume, {0: {0: 0.5, 1: 0.5}, 1: {0: 0.5, 1: 0.5}}, defer=True, events=events)[0]
        self.assertAlmostEqual(level.iloc[2], 1000.0)
        self.assertAlmostEqual(level.iloc[3], 1650.0)   # A 50 * 7 + B 65 * 20

    def test_merger_into_an_acquirer_listed_later_is_not_sold_as_delisted(self):
        # A's price stops after day 1 and its acquirer B lists on day 4. Before the fix (commit 5839003)
        # A was sold as delisted on day 2 and never converted: the index stayed at 1000.
        price, volume = table({"A": [10, 10, NAN, NAN, NAN], "B": [NAN, NAN, NAN, NAN, 5]})
        events = {4: [(0, 1, [(1, 1.2)])]}
        level = H.simulate(price, volume, {0: {0: 1.0}}, defer=True, events=events)[0]
        self.assertEqual(level.round(9).tolist(), [1000.0] * 4 + [1200.0])

    def test_cash_merger(self):
        price, volume = table({"A": [10, 10, NAN], "B": [10, 10, 10]})
        events = {2: [(0, 1, [(-1, 1.1)])]}
        level = H.simulate(price, volume, {0: {0: 1.0}}, defer=True, events=events)[0]
        self.assertAlmostEqual(level.iloc[-1], 1100.0)

    def test_weight_for_a_merged_stock_goes_to_its_acquirer(self):
        price, volume = table({"A": [10, 10, NAN, NAN, NAN], "B": [10, 10, 10, 20, 40], "C": [10] * 5})
        events = {2: [(0, 1, [(1, 1.0)])]}
        requests = {0: {0: 0.5, 2: 0.5}, 3: {0: 1.0}}
        level = H.simulate(price, volume, requests, defer=True, events=events)[0]
        # day 3: value 1500 all into B at 20 (75 units); day 4: 75 * 40
        self.assertAlmostEqual(level.iloc[-1], 3000.0)

    def test_missing_base_day_price_stops(self):
        price, volume = table({"A": [10, NAN, 6], "C": [NAN, NAN, 8]})
        with self.assertRaises(SystemExit):
            H.simulate(price, volume, {0: {0: 1.0}}, defer=True, events={2: [(0, 1, [(0, 0.6), (1, 0.4)])]})

    def test_load_events_reads_the_file(self):
        price, _ = table({"A": [10, 10, 6], "C": [NAN, NAN, 8]})
        rows = pd.DataFrame({"stock_code": ["A", "A"], "base_day": [price.index[1].date()] * 2,
                             "day": [price.index[2].date()] * 2, "receive": ["A", "C"], "value_ratio": [0.6, 0.4]})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "events.csv"
            rows.to_csv(path, index=False)
            events = H.load_events(str(path), price.index, {"A": 0, "C": 1})
        self.assertEqual(events, {2: [(0, 1, [(0, 0.6), (1, 0.4)])]})


class CapTests(unittest.TestCase):
    def test_capped_passes_the_excess_on_in_proportion(self):
        np.testing.assert_allclose(H.capped(np.array([0.6, 0.3, 0.1]), 0.5), [0.5, 0.375, 0.125])

    def test_capped_refuses_an_impossible_cap(self):
        with self.assertRaises(SystemExit):
            H.capped(np.array([0.5, 0.5]), 0.4)

    def test_breach_cuts_back_to_the_cap_after_the_lag(self):
        price, volume = table({"A": [10, 40, 40, 80], "B": [10] * 4, "C": [10] * 4})
        requests = {0: {0: 1 / 3, 1: 1 / 3, 2: 1 / 3}}
        level = H.simulate(price, volume, requests, defer=False, breach=0.6, breach_cap=0.5, breach_lag=1)[0]
        # day 1: A is 2/3 of the index; day 2: cut to 50/25/25 of 2000; day 3: A doubles, 25 units * 80 + 1000
        self.assertEqual(level.attrs["breaches"][0], price.index[1].date())
        self.assertAlmostEqual(level.iloc[-1], 3000.0)
        self.assertAlmostEqual(H.simulate(price, volume, requests, defer=False)[0].iloc[-1], 10000 / 3)


if __name__ == "__main__":
    unittest.main()
