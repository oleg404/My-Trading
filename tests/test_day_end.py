"""Offline tests for the day-end close (tradingagents/dashboard/day_end.py): in the last ten minutes of the stock
session a stock winner that has covered nine tenths of the way from its entry to its target is closed in full, so
it is not carried overnight for the last fraction. Coins, losers and winners still far from the target are left
alone. No model, no network.

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../tests/test_day_end.py -v
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

HOME = tempfile.mkdtemp(prefix="desk-day-end-")
os.environ["TRADINGAGENTS_HOME"] = HOME
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tradingagents" / "dashboard"))

import checks  # noqa: E402
import day_end  # noqa: E402
import lessons  # noqa: E402
import market_hours  # noqa: E402
import portfolios  # noqa: E402
import store  # noqa: E402

SHORT = {"ticker": "CBRS", "quantity": -3, "average_price": 126.43, "stop": 137.8, "target": 105.0}
LONG = {"ticker": "NVDA", "quantity": 4, "average_price": 100.0, "stop": 92.0, "target": 120.0}


def ny(*args) -> float:
    return datetime(*args, tzinfo=market_hours.NY).timestamp()


LAST_MINUTES = ny(2026, 12, 4, 15, 52)  # a Friday, eight minutes before the close


def quotes(**prices):
    return mock.patch.object(store, "quotes", lambda tickers: {t: {"price": prices.get(t), "previous": None} for t in tickers})


class DueTest(unittest.TestCase):
    def test_progress_runs_from_the_entry_to_the_target_on_either_side(self):
        self.assertAlmostEqual(day_end.progress(LONG, 110.0), 0.5)
        self.assertAlmostEqual(day_end.progress(LONG, 96.0), -0.2)   # a loser
        self.assertAlmostEqual(day_end.progress(SHORT, 105.3), 0.986, places=3)
        self.assertAlmostEqual(day_end.progress(SHORT, 130.0), -0.1666, places=3)

    def test_a_winner_nine_tenths_of_the_way_is_due(self):
        self.assertTrue(day_end.due(SHORT, 105.3))    # 0.3% from the target
        self.assertTrue(day_end.due(LONG, 118.0))     # exactly nine tenths
        self.assertTrue(day_end.due(LONG, 121.0))     # past it: the target watcher's, but never left behind

    def test_a_winner_still_on_its_way_and_a_loser_are_not(self):
        self.assertFalse(day_end.due(LONG, 117.0))    # 85% of the way
        self.assertFalse(day_end.due(SHORT, 112.0))   # 67% of the way
        self.assertFalse(day_end.due(SHORT, 130.0))

    def test_nothing_is_due_without_a_price_or_a_target_on_the_winning_side(self):
        self.assertFalse(day_end.due(LONG, None))
        self.assertFalse(day_end.due({**LONG, "target": None}, 119.0))
        self.assertFalse(day_end.due({**LONG, "target": 95.0}, 119.0))  # a target behind the entry measures nothing


class SweepTest(unittest.TestCase):
    def setUp(self):
        store.DASH.mkdir(parents=True, exist_ok=True)
        portfolios.DIR.mkdir(parents=True, exist_ok=True)
        for f in list(portfolios.DIR.glob("*.json")) + [portfolios.REGISTRY, checks.PREFS_FILE]:
            f.unlink(missing_ok=True)
        portfolios._migrate(force_new=True)
        portfolios.set_cash({"cash": 10000})
        store._quotes.clear()
        p = mock.patch.object(store, "levels", return_value={"atrPct": 2.0})
        p.start(); self.addCleanup(p.stop)
        with quotes():
            portfolios.record_trade({"ticker": "CBRS", "side": "sell", "quantity": 3, "price": 126.43, "stop": 137.8, "target": 105.0})
            portfolios.record_trade({"ticker": "NVDA", "side": "buy", "quantity": 4, "price": 100.0, "stop": 92.0, "target": 120.0})
            portfolios.record_trade({"ticker": "SOL-USD", "side": "sell", "quantity": 2, "price": 150.0, "stop": 160.0, "target": 130.0})

    def held(self):
        return {p["ticker"]: p["quantity"] for p in portfolios.book()["positions"]}

    def test_the_winner_at_its_target_is_closed_in_the_last_minutes_and_the_rest_stay(self):
        with quotes(**{"CBRS": 105.3, "NVDA": 110.0, "SOL-USD": 130.5}):
            out = day_end.sweep(notify := mock.Mock(), LAST_MINUTES)
        self.assertEqual(self.held(), {"NVDA": 4.0, "SOL-USD": -2.0})  # NVDA is halfway; a coin has no day end
        self.assertEqual([(o["ticker"], o["action"], o["price"], o["pnlPct"]) for o in out], [("CBRS", "COVER", 105.3, 16.71)])
        notify.assert_called_once()
        self.assertIn("Day end COVER CBRS", notify.call_args.args[0])
        last = portfolios.book()["trades"][0]
        self.assertEqual((last["ticker"], last["side"], last["quantity"]), ("CBRS", "buy", 3.0))
        self.assertTrue(last["note"].startswith("Day end COVER: 0.3% left to the target 105.00"))
        self.assertEqual(lessons.round_trips(portfolios.book()["trades"])[-1]["exitKind"], "day end")

    def test_a_long_near_its_target_is_sold(self):
        with quotes(**{"CBRS": 120.0, "NVDA": 118.5, "SOL-USD": 149.0}):
            out = day_end.sweep(mock.Mock(), LAST_MINUTES)
        self.assertEqual(self.held(), {"CBRS": -3.0, "SOL-USD": -2.0})
        self.assertEqual((out[0]["ticker"], out[0]["action"]), ("NVDA", "SELL"))

    def test_nothing_is_closed_before_the_last_ten_minutes_or_while_the_market_is_closed(self):
        with quotes(**{"CBRS": 105.3, "NVDA": 119.0}):
            for when in (ny(2026, 12, 4, 15, 49), ny(2026, 12, 4, 11, 0), ny(2026, 12, 4, 16, 0), ny(2026, 12, 5, 15, 55)):
                self.assertEqual(day_end.sweep(mock.Mock(), when), [], when)
        self.assertEqual(len(self.held()), 3)

    def test_a_half_day_ends_at_one(self):
        with quotes(**{"CBRS": 105.3, "NVDA": 110.0}):
            self.assertEqual(day_end.sweep(mock.Mock(), ny(2026, 12, 24, 15, 55)), [])  # long after that day's close
            out = day_end.sweep(mock.Mock(), ny(2026, 12, 24, 12, 55))
        self.assertEqual([o["ticker"] for o in out], ["CBRS"])

    def test_the_automatic_exit_switch_turns_it_off(self):
        checks.save_prefs({**checks.DEFAULT_PREFS, "autoExit": False})
        with quotes(**{"CBRS": 105.3}):
            self.assertEqual(day_end.sweep(mock.Mock(), LAST_MINUTES), [])
        self.assertEqual(len(self.held()), 3)

    def test_a_missing_quote_leaves_the_position(self):
        with quotes(**{"NVDA": 110.0}):
            self.assertEqual(day_end.sweep(mock.Mock(), LAST_MINUTES), [])
        self.assertEqual(len(self.held()), 3)


if __name__ == "__main__":
    unittest.main()
