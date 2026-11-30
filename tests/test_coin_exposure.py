"""Offline tests for coins as one bet (Nov 26 2026): while BTC's move has stalled coin positions stop at half a book
(risk.room) and a trade opens and tops up at half size (risk.stalled), a live move fills the book, one workflow
trades a book (workflows._one_per_book), and the book's curve gets its benchmark line (benchmark.py). No model, no
network.

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../tests/test_coin_exposure.py -v
"""

import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

import test_workflows as tw  # noqa: E402  sets the desk's home first; imported whole so its tests do not run twice here

import benchmark  # noqa: E402
import portfolios  # noqa: E402
import position_review  # noqa: E402
import risk  # noqa: E402
import workflows  # noqa: E402

STALLED = {"sides": ["short"], "live": ["long"], "why": "BTC-USD has made no new 72-hour low in 24 hours"}
FALLING = {"sides": ["long"], "live": ["short"], "why": ""}


def falling(hours=72):
    return [100.0 - i * 0.1 for i in range(hours)]


class RoomTest(unittest.TestCase):
    def test_coins_stop_at_half_a_book_while_the_move_has_stalled(self):
        pos = [{"ticker": "SOL-USD", "quantity": -10.0, "average_price": 200.0}]  # $2,000 of a $10,000 book
        r = risk.room(pos, {}, 10000.0, "crypto")
        self.assertEqual((round(r["room"], 1), r["limit"], round(r["invested"], 1)), (30.0, 50.0, 20.0))
        self.assertIn("coins stop at 50% of a book while BTC-USD's move has stalled", r["why"])

    def test_a_live_move_fills_the_book(self):
        pos = [{"ticker": "SOL-USD", "quantity": -30.0, "average_price": 200.0}]  # $6,000: over the coin limit
        self.assertLess(risk.room(pos, {}, 10000.0, "crypto")["room"], 0)
        r = risk.room(pos, {}, 10000.0, "crypto", live=True)
        self.assertEqual((round(r["room"], 1), r["limit"], r["coins"]), (35.0, 95.0, False))
        self.assertIn("fill a book to 95%", r["why"])

    def test_stocks_keep_the_book_limit_and_coins_count_apart_in_a_mixed_book(self):
        pos = [{"ticker": "NVDA", "quantity": 30.0, "average_price": 100.0}, {"ticker": "SOL-USD", "quantity": -20.0, "average_price": 200.0}]
        self.assertAlmostEqual(risk.room(pos, {}, 10000.0, "stocks")["room"], 95.0 - 70.0)  # 30% stocks + 40% coins
        coins = risk.room(pos, {}, 10000.0, "crypto")
        self.assertEqual((round(coins["room"], 1), coins["coins"]), (10.0, True))  # 50 - 40, tighter than 95 - 70
        self.assertIn("40% of the book is in coins", coins["why"])


class StalledTest(unittest.TestCase):
    def test_a_fall_with_a_fresh_low_is_alive(self):
        s = risk.stalled_from("crypto", falling())
        self.assertEqual((s["sides"], s["live"]), (["long"], ["short"]))  # the high is three days old
        self.assertIn("coin shorts go on at full size and fill a book to 95%", s["now"])

    def test_a_fall_whose_low_is_over_a_day_old_has_stalled(self):
        closes = falling(48) + [96.0] * 24  # the low (95.3) was set 24+ hours ago, then a bounce
        s = risk.stalled_from("crypto", closes)
        self.assertIn("short", s["sides"])
        self.assertNotIn("short", s["live"])
        self.assertIn("50% size", s["why"])
        self.assertIn("stop once coins are 50% of a book", s["now"])

    def test_stocks_and_short_histories_are_left_alone(self):
        self.assertEqual(risk.stalled_from("stocks", [96.0] * 72)["sides"], [])
        unknown = risk.stalled_from("crypto", [96.0] * 10)  # no closes: neither half size nor the wider limit
        self.assertEqual((unknown["sides"], unknown["live"]), ([], []))


class SizingTest(unittest.TestCase):
    setUp, tearDown = tw.WorkflowTest.setUp, tw.WorkflowTest.tearDown
    run_pass, book, hold = tw.WorkflowTest.run_pass, tw.WorkflowTest.book, tw.WorkflowTest.hold

    def short_pass(self, ticker="SOL-USD"):
        return self.run_pass(tw.scan([tw.studied(ticker, lean="short")], [tw.pick(ticker, "STRONG SELL", "short")]))

    def test_a_stalled_fall_opens_shorts_at_half_size(self):
        with mock.patch.object(risk, "stalled", return_value=STALLED):
            d = self.short_pass()["decisions"][0]
        self.assertEqual((d["action"], d["pct"]), ("opened", 2.5))
        self.assertIn("the move has stalled", d["note"])
        self.assertIn("(half: the move has stalled)", self.book()["trades"][0]["note"])

    def test_a_live_fall_opens_at_full_size(self):
        d = self.short_pass()["decisions"][0]
        self.assertEqual((d["action"], d["pct"]), ("opened", 5.0))

    def test_a_coin_book_at_its_coin_limit_takes_nothing_more(self):
        self.hold("ETH-USD", "sell", 0.125)  # $500: 5% of the book, one position at the cap
        with mock.patch.object(risk, "COIN_INVESTED_PCT", 5.0):  # ten such positions are the real 50%
            d = self.short_pass()["decisions"][0]
            self.assertEqual((d["action"], d["reason"]), ("skipped", "invested"))
            self.assertIn("coins stop at 5% of a book", d["note"])
            self.assertIn("the desk's limit of 5% while BTC-USD's move has stalled", workflows.no_room(self.w, self.book()))
        self.assertEqual(self.short_pass()["decisions"][0]["action"], "opened")  # under 50% it trades

    def test_a_live_fall_fills_the_book_past_the_coin_limit(self):
        self.hold("ETH-USD", "sell", 0.125)  # $500: at a coin limit of 5%
        with mock.patch.object(risk, "COIN_INVESTED_PCT", 5.0), mock.patch.object(risk, "stalled", return_value=FALLING):
            self.assertIsNone(workflows.no_room(self.w, self.book()))
            d = self.short_pass()["decisions"][0]
        self.assertEqual((d["action"], d["pct"]), ("opened", 5.0))

    def test_the_review_tops_up_to_half_size_only_while_the_move_has_stalled(self):
        self.hold("SOL-USD", "sell", 2.0)  # $400: 4% of the book
        with mock.patch.object(risk, "stalled", return_value=STALLED):
            self.assertIsNone(position_review.top_up(self.pid, "SOL-USD", {"decision": "SELL"}))  # 4% is over the 2.5% half size
        self.assertIsNotNone(position_review.top_up(self.pid, "SOL-USD", {"decision": "SELL"}))

    def test_the_review_tops_up_past_the_coin_limit_only_while_the_move_is_live(self):
        self.hold("SOL-USD", "sell", 2.0)  # $400: 4% of the book, already the whole coin limit below
        with mock.patch.object(risk, "COIN_INVESTED_PCT", 4.0):
            self.assertIsNone(position_review.top_up(self.pid, "SOL-USD", {"decision": "SELL"}))
            with mock.patch.object(risk, "stalled", return_value=FALLING):
                self.assertIsNotNone(position_review.top_up(self.pid, "SOL-USD", {"decision": "SELL"}))


class OnePerBookTest(unittest.TestCase):
    setUp, tearDown = tw.WorkflowTest.setUp, tw.WorkflowTest.tearDown

    def test_a_second_workflow_on_a_book_is_refused_until_the_first_is_off(self):
        made = workflows.create({"name": "First", "portfolio": self.pid})
        first = next(w for w in made["workflows"] if w["name"] == "First")
        with self.assertRaisesRegex(ValueError, "one workflow per book"):
            workflows.create({"name": "Second", "portfolio": self.pid})
        workflows.create({"name": "Second", "portfolio": self.pid, "enabled": False})  # off is fine
        second = next(w for w in workflows.docs() if w["name"] == "Second")
        with self.assertRaisesRegex(ValueError, "First already trades"):
            workflows.update(second["id"], {"enabled": True})
        workflows.update(first["id"], {"enabled": False})
        workflows.update(second["id"], {"enabled": True})
        workflows.update(second["id"], {"maxPositions": 10})  # editing the one that trades is fine
        for w in workflows.docs():
            workflows.delete(w["id"])


class BenchmarkTest(unittest.TestCase):
    def test_the_net_short_is_carried_in_the_benchmark(self):
        d0 = datetime(2026, 11, 18, 12)
        t = lambda days: (d0 + timedelta(days=days)).timestamp()
        trades = [{"time": t(0), "ticker": "SOL-USD", "side": "sell", "quantity": 25.0, "price": 200.0},   # $5,000 short
                  {"time": t(1), "ticker": "SOL-USD", "side": "buy", "quantity": 12.5, "price": 190.0},    # half covered
                  {"time": t(1), "ticker": "NVDA", "side": "buy", "quantity": 10.0, "price": 100.0}]       # another market: left out
        curve = [{"date": "2026-11-18", "equity": 10000.0}, {"date": "2026-11-19", "equity": 10250.0}, {"date": "2026-11-20", "equity": 10300.0}]
        closes = [{"date": "2026-11-18", "close": 100.0}, {"date": "2026-11-19", "close": 90.0}, {"date": "2026-11-20", "close": 99.0}]
        self.assertEqual(benchmark.exposures(trades, ["2026-11-18", "2026-11-19"], "crypto"), {"2026-11-18": -5000.0, "2026-11-19": -2500.0})
        pts = benchmark.curve_from(trades, curve, closes, "crypto")
        # day 1: -5,000 x -10% = +500; day 2: -2,500 x +10% = -250
        self.assertEqual([p["equity"] for p in pts], [10000.0, 10500.0, 10250.0])

    def test_a_book_of_both_markets_has_no_line(self):
        with mock.patch.object(portfolios, "book", return_value={"id": "x", "rule": "any", "trades": []}):
            self.assertEqual(benchmark.for_book("x")["points"], [])


if __name__ == "__main__":
    unittest.main()
