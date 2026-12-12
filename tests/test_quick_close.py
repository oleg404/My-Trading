"""Offline tests for the Portfolio tab's one-click closes (tradingagents/dashboard/quick_close.py): close a whole
position at the live quote, or half of it with the stop on the rest moved to the entry so it cannot turn into a loss.
No model, no network.

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../tests/test_quick_close.py -v
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOME = tempfile.mkdtemp(prefix="desk-quick-close-")
os.environ["TRADINGAGENTS_HOME"] = HOME
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tradingagents" / "dashboard"))

import portfolios  # noqa: E402
import quick_close  # noqa: E402
import store  # noqa: E402


def quotes(**prices):
    prices = {k.replace("_", "-"): v for k, v in prices.items()}
    return mock.patch.object(store, "quotes", lambda tickers: {t: {"price": prices.get(t), "previous": None} for t in tickers})


class QuickCloseTest(unittest.TestCase):
    def setUp(self):
        store.DASH.mkdir(parents=True, exist_ok=True)
        portfolios.DIR.mkdir(parents=True, exist_ok=True)
        for f in list(portfolios.DIR.glob("*.json")) + [portfolios.REGISTRY]:
            f.unlink(missing_ok=True)
        portfolios._migrate(force_new=True)
        portfolios.set_cash({"cash": 100000})
        self.levels = mock.patch.object(store, "levels", return_value={"atrPct": 2.0})
        self.levels.start()
        self.addCleanup(self.levels.stop)

    def open(self, ticker, side, qty, price, **plan):
        with quotes(**{ticker.replace("-", "_"): price}):
            return portfolios.record_trade({"ticker": ticker, "side": side, "quantity": qty, "price": price, **plan})

    def held(self, data, ticker):
        return next((p for p in data["positions"] if p["ticker"] == ticker), None)

    def test_close_all_sells_a_long_at_the_live_quote(self):
        self.open("SOL-USD", "buy", 10, 100)
        with quotes(SOL_USD=110):
            data = quick_close.close({"ticker": "SOL-USD", "part": "all"})
        self.assertIsNone(self.held(data, "SOL-USD"))
        t = data["trades"][0]
        self.assertEqual((t["side"], t["quantity"], t["price"]), ("sell", 10, 110))

    def test_close_all_covers_a_short(self):
        self.open("ETH-USD", "sell", 2, 2000)
        with quotes(ETH_USD=2100):
            data = quick_close.close({"ticker": "ETH-USD", "part": "all"})
        self.assertIsNone(self.held(data, "ETH-USD"))
        self.assertEqual(data["trades"][0]["side"], "buy")

    def test_half_with_stop_to_entry_keeps_the_target_and_moves_only_the_stop(self):
        before = self.held(self.open("ETH-USD", "sell", 2, 2000, stop=2100, target=1800), "ETH-USD")
        with quotes(ETH_USD=1900):
            data = quick_close.close({"ticker": "ETH-USD", "part": "half", "stopToEntry": True})
        rest = self.held(data, "ETH-USD")
        self.assertEqual(rest["quantity"], -1)
        self.assertEqual(rest["stop"], 2000)
        self.assertEqual((rest["target"], rest["review_by"]), (before["target"], before["review_by"]))
        self.assertIn("after closing half", rest["levels"])
        self.assertEqual(self.held(portfolios.book(), "ETH-USD")["stop"], 2000)  # saved, not just returned

    def test_stop_to_entry_is_refused_when_the_position_is_not_in_profit(self):
        self.open("SOL-USD", "buy", 10, 100)
        with quotes(SOL_USD=95), self.assertRaises(ValueError) as err:
            quick_close.close({"ticker": "SOL-USD", "part": "half", "stopToEntry": True})
        self.assertIn("not in profit", str(err.exception))
        self.assertEqual(self.held(portfolios.book(), "SOL-USD")["quantity"], 10)  # nothing was sold

    def test_half_of_a_stock_held_in_whole_shares_is_whole_shares(self):
        self.open("NVDA", "buy", 7, 100)
        with quotes(NVDA=120):
            data = quick_close.close({"ticker": "NVDA", "part": "half", "stopToEntry": True})
        self.assertEqual(self.held(data, "NVDA")["quantity"], 4)

    def test_no_quote_or_no_position_is_refused(self):
        self.open("SOL-USD", "buy", 10, 100)
        with quotes(), self.assertRaises(ValueError):
            quick_close.close({"ticker": "SOL-USD", "part": "all"})
        with quotes(ADA_USD=1), self.assertRaises(ValueError):
            quick_close.close({"ticker": "ADA-USD", "part": "all"})
        with self.assertRaises(ValueError):
            quick_close.close({"ticker": "SOL-USD", "part": "most"})


if __name__ == "__main__":
    unittest.main()
