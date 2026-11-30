"""Offline tests for the desk's Alpaca paper link (tradingagents/dashboard/alpaca_paper.py): which Alpaca stock a
ticker maps to, how a paper trade becomes a paper order there, what is skipped or refused, and when a trade is queued
at all. No network and no keys: Alpaca is a made-up broker that fills every market order 0.1% worse than its price
and keeps Alpaca's own rules (whole shares for shorts, day orders for fractions, no order against a resting stop).

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../tests/test_alpaca_paper.py -v
"""

import io
import json
import unittest
import urllib.error
import urllib.request
import uuid
from decimal import Decimal
from unittest import mock

from alpaca_fake import Broker  # points the desk at a temp folder and sets the import path before the desk loads

import alpaca_paper  # noqa: E402
import portfolios  # noqa: E402
import store  # noqa: E402

REAL_SEND = alpaca_paper._send


def trade(before, after, ticker="NVDA", price=150.0, **more):
    return {"portfolio": "x", "ticker": ticker, "before": before, "after": after, "price": price, "note": "test", **more}


class DeskCase(unittest.TestCase):
    keys = ("paper-key", "paper-secret")

    def setUp(self):
        self.alpaca = Broker()
        for name, value in {"_send": self.alpaca, "_keys": lambda: self.keys, "_start": lambda: None, "FILL_PAUSE": 0, "CANCEL_PAUSE": 0}.items():
            patch = mock.patch.object(alpaca_paper, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        alpaca_paper._cache.clear()
        while not alpaca_paper._queue.empty():
            alpaca_paper._queue.get()
        for f in (alpaca_paper.LOG, alpaca_paper.PREFS):
            f.unlink(missing_ok=True)

    def copy(self, *args, **kwargs):
        return alpaca_paper.handle(trade(*args, **kwargs))

    def sent(self, kind="market"):
        """The orders the desk asked for, as it asked for them."""
        return [json.loads(c["data"]) for c in self.alpaca.calls if c["method"] == "POST" and json.loads(c["data"])["type"] == kind]


class SymbolTest(DeskCase):
    def test_a_ticker_maps_to_its_alpaca_symbol(self):
        self.assertEqual(alpaca_paper.asset("nvda")["symbol"], "NVDA")
        self.assertEqual(alpaca_paper.asset("BRK-B")["symbol"], "BRK.B")  # the desk writes share classes with a dash

    def test_the_asset_says_whether_it_trades_in_fractions_and_can_be_shorted(self):
        self.assertEqual({k: alpaca_paper.asset("BRK-B")[k] for k in ("fractionable", "shortable")}, {"fractionable": False, "shortable": True})
        self.assertFalse(alpaca_paper.asset("HTB")["shortable"])

    def test_no_asset_for_a_coin_or_a_stock_alpaca_does_not_list(self):
        self.assertIsNone(alpaca_paper.asset("BTC-USD"))
        self.assertEqual(self.alpaca.calls, [])  # a coin is not even asked about
        self.assertIsNone(alpaca_paper.asset("ZZZZ"))

    def test_an_asset_is_read_once(self):
        alpaca_paper.asset("NVDA")
        alpaca_paper.asset("NVDA")
        alpaca_paper.asset("ZZZZ")
        alpaca_paper.asset("ZZZZ")
        self.assertEqual(len(self.alpaca.calls), 2)


class RequestTest(DeskCase):
    def test_every_call_goes_to_the_paper_address_with_the_key(self):
        self.copy(0, 3.3333)
        alpaca_paper.overview()
        self.assertTrue(self.alpaca.calls)
        for call in self.alpaca.calls:
            self.assertTrue(call["url"].startswith("https://paper-api.alpaca.markets/v2/"), call["url"])
            self.assertEqual((call["headers"]["APCA-API-KEY-ID"], call["headers"]["APCA-API-SECRET-KEY"]), self.keys)

    def test_no_keys_means_no_call(self):
        self.keys = ("", "")
        self.assertEqual(self.copy(0, 3.3333)[0]["status"], "rejected")
        self.assertEqual(self.alpaca.calls, [])

    def test_a_refusal_is_read_with_its_status_and_an_empty_answer_as_none(self):
        class Reply(io.BytesIO):
            status = 204

        def answer(code, body):
            return mock.patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError("u", code, "no", {}, io.BytesIO(body)))
        with answer(403, b'{"code": 40310000, "message": "insufficient buying power"}'):
            self.assertEqual(REAL_SEND("GET", "https://paper-api.alpaca.markets/v2/x", {}, None), (403, {"code": 40310000, "message": "insufficient buying power"}))
        with answer(502, b"<html>bad gateway</html>"), self.assertRaises(OSError):
            REAL_SEND("GET", "https://paper-api.alpaca.markets/v2/x", {}, None)
        with mock.patch("urllib.request.urlopen", return_value=Reply(b"")):
            self.assertEqual(REAL_SEND("DELETE", "https://paper-api.alpaca.markets/v2/x", {}, None), (204, None))


class CopyTest(DeskCase):
    def test_a_new_long_sends_a_market_buy_of_the_same_size(self):
        rows = self.copy(0, 3.3333)
        order = self.sent()[0]
        self.assertEqual({k: order[k] for k in ("symbol", "qty", "side", "type", "time_in_force")},
                         {"symbol": "NVDA", "qty": "3.3333", "side": "buy", "type": "market", "time_in_force": "day"})
        self.assertTrue(order["client_order_id"].startswith("desk-"))
        self.assertEqual((rows[0]["status"], rows[0]["action"], rows[0]["side"], rows[0]["alpacaQty"]), ("filled", "open", "buy", 3.3333))

    def test_a_new_short_is_sent_in_whole_shares(self):
        row = self.copy(0, -3.5047)[0]
        self.assertEqual((self.sent()[0]["side"], self.sent()[0]["qty"]), ("sell", "3"))
        self.assertEqual((row["status"], row["alpacaQty"], row["paperQty"]), ("filled", 3.0, 3.5047))

    def test_a_short_of_less_than_one_share_is_skipped(self):
        row = self.copy(0, -0.6)[0]
        self.assertEqual(row["status"], "skipped")
        self.assertIn("whole shares", row["why"])
        self.assertEqual(self.sent(), [])

    def test_a_stock_without_fractions_is_bought_in_whole_shares(self):
        self.assertEqual(self.copy(0, 2.7, ticker="BRK-B", price=480.0)[0]["status"], "filled")
        self.assertEqual((self.sent()[0]["symbol"], self.sent()[0]["qty"]), ("BRK.B", "2"))
        row = self.copy(0, 0.7, ticker="BRK-B", price=480.0)[0]
        self.assertEqual(row["status"], "skipped")
        self.assertIn("fractions", row["why"])

    def test_a_stock_that_cannot_be_borrowed_is_not_shorted(self):
        row = self.copy(0, -10.0, ticker="HTB", price=20.0)[0]
        self.assertEqual(row["status"], "skipped")
        self.assertIn("cannot be sold short", row["why"])
        self.assertEqual(self.sent(), [])

    def test_the_row_says_how_far_the_fill_sat_from_the_paper_price(self):
        buy = self.copy(0, 3.3333)[0]
        sell = self.copy(0, -3.0, ticker="AAPL", price=200.0)[0]
        self.assertAlmostEqual(buy["alpacaPrice"], 150.15)
        self.assertAlmostEqual(buy["gapPct"], 0.1)  # bought 0.1% higher than paper: worse
        self.assertAlmostEqual(sell["gapPct"], 0.1)  # sold 0.1% lower than paper: worse

    def test_adding_to_a_position_sends_only_what_was_added(self):
        self.copy(0, 2.0)
        row = self.copy(2.0, 3.5)[0]
        self.assertEqual((row["action"], self.sent()[1]["side"], self.sent()[1]["qty"]), ("add", "buy", "1.5"))

    def test_adding_to_a_short_sends_the_whole_shares_added(self):
        self.copy(0, -3.0)
        row = self.copy(-3.0, -5.6)[0]
        self.assertEqual((row["action"], self.sent()[1]["side"], self.sent()[1]["qty"]), ("add", "sell", "2"))

    def test_a_close_of_a_position_alpaca_never_had_is_skipped(self):
        row = self.copy(3.0, 0)[0]
        self.assertEqual((row["status"], row["action"]), ("skipped", "close"))
        self.assertIn("opened before the link", row["why"])
        self.assertEqual(self.sent(), [])

    def test_a_close_is_skipped_when_alpaca_holds_the_other_side(self):
        self.alpaca.positions["NVDA"] = Decimal("-3")
        self.assertEqual(self.copy(3.0, 0)[0]["status"], "skipped")
        self.assertEqual(self.sent(), [])

    def test_a_full_close_closes_all_alpaca_holds(self):
        self.alpaca.positions["NVDA"] = Decimal("3.3333")
        row = self.copy(3.5, 0)[0]
        self.assertEqual((self.sent()[0]["side"], self.sent()[0]["qty"], row["action"]), ("sell", "3.3333", "close"))
        self.assertEqual(self.alpaca.positions["NVDA"], 0)

    def test_a_half_close_closes_half_of_what_alpaca_holds(self):
        self.alpaca.positions["NVDA"] = Decimal("3.3333")
        row = self.copy(4.0, 2.0)[0]
        self.assertEqual((self.sent()[0]["qty"], row["action"]), ("1.66665", "reduce"))
        self.assertAlmostEqual(row["paperQty"], 2.0)

    def test_half_of_a_short_is_covered_in_whole_shares(self):
        self.alpaca.positions["NVDA"] = Decimal("-3")
        self.copy(-3.5, -1.75)
        self.assertEqual((self.sent()[0]["side"], self.sent()[0]["qty"]), ("buy", "1"))

    def test_a_reduction_of_less_than_one_share_of_a_short_is_skipped(self):
        self.alpaca.positions["NVDA"] = Decimal("-1")
        row = self.copy(-1.5, -0.75)[0]
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(self.sent(), [])

    def test_a_flip_closes_the_alpaca_position_then_opens_the_other_side(self):
        self.alpaca.positions["NVDA"] = Decimal("-3")
        rows = self.copy(-3.5, 3.5)
        self.assertEqual([(r["action"], r["status"]) for r in rows], [("close", "filled"), ("open", "filled")])
        self.assertEqual([(o["side"], o["qty"]) for o in self.sent()], [("buy", "3"), ("buy", "3.5")])
        self.assertEqual(self.alpaca.positions["NVDA"], Decimal("3.5"))

    def test_a_stock_alpaca_does_not_trade_is_skipped(self):
        row = self.copy(0, 10.0, ticker="ZZZZ", price=5.0)[0]
        self.assertEqual(row["status"], "skipped")
        self.assertIn("Alpaca does not trade ZZZZ", row["why"])
        self.assertEqual(self.sent(), [])

    def test_a_refused_order_is_logged_with_alpacas_reason(self):
        self.alpaca.refuse = True
        row = self.copy(0, 3.3333)[0]
        self.assertEqual(row["status"], "rejected")
        self.assertIn("insufficient buying power", row["why"])

    def test_an_unreachable_broker_is_logged_not_raised(self):
        self.alpaca.down = True
        self.assertEqual(self.copy(0, 3.3333)[0]["status"], "error")

    def test_an_order_placed_while_the_market_is_closed_is_marked_sent(self):
        self.alpaca.closed = True
        row = self.copy(0, 3.3333)[0]
        self.assertEqual((row["status"], row["alpacaQty"], len(self.sent())), ("sent", 3.3333, 1))
        self.assertNotIn("gapPct", row)

    def test_a_sent_order_gets_its_fill_once_the_market_opens(self):
        self.alpaca.closed = True
        self.copy(0, 3.3333)
        self.assertEqual(alpaca_paper.settle(), 0)
        self.alpaca.open_market()
        self.assertEqual(alpaca_paper.settle(), 1)
        row = store.read_json(alpaca_paper.LOG, [])[0]
        self.assertEqual((row["status"], row["alpacaQty"]), ("filled", 3.3333))
        self.assertAlmostEqual(row["gapPct"], 0.1)
        self.assertNotIn("why", row)
        self.assertEqual(alpaca_paper.settle(), 0)

    def test_a_sent_order_alpaca_ended_unfilled_is_marked_rejected(self):
        self.alpaca.closed = True
        self.copy(0, 3.3333)
        next(iter(self.alpaca.orders.values()))["status"] = "expired"
        self.assertEqual(alpaca_paper.settle(), 1)
        row = store.read_json(alpaca_paper.LOG, [])[0]
        self.assertEqual(row["status"], "rejected")
        self.assertIn("expired", row["why"])

    def test_every_row_lands_in_the_log_newest_first(self):
        self.copy(0, 3.3333)
        self.copy(0, 10.0, ticker="ZZZZ", price=5.0)
        self.assertEqual([r["ticker"] for r in store.read_json(alpaca_paper.LOG, [])], ["ZZZZ", "NVDA"])

    def test_a_failure_is_announced_and_a_skip_is_not(self):
        with mock.patch.object(alpaca_paper, "notify") as said:
            self.copy(0, 10.0, ticker="ZZZZ", price=5.0)
            said.assert_not_called()
            self.alpaca.refuse = True
            self.copy(0, 3.3333)
            said.assert_called_once()
            self.assertIn("NVDA", said.call_args[0][0])


class RestingStopTest(DeskCase):
    """Alpaca refuses an order against a resting stop, and a stop keeps the shares it would sell. So the desk's stop
    is taken off before any order in that stock; alpaca_stops puts it back for what is left."""

    def test_the_desks_stop_is_cancelled_before_the_position_is_closed(self):
        self.alpaca.positions["NVDA"] = Decimal("2")
        stop = self.alpaca.rest("NVDA", 142.5)
        row = self.copy(2.0, 0)[0]
        self.assertEqual((row["status"], stop["status"], self.alpaca.positions["NVDA"]), ("filled", "canceled", 0))

    def test_the_desks_stop_is_cancelled_before_a_top_up(self):
        self.alpaca.positions["NVDA"] = Decimal("2")
        stop = self.alpaca.rest("NVDA", 142.5)
        row = self.copy(2.0, 3.5)[0]
        self.assertEqual((row["status"], stop["status"], self.alpaca.positions["NVDA"]), ("filled", "canceled", Decimal("3.5")))

    def test_an_order_that_is_not_the_desks_is_left_alone(self):
        self.alpaca.positions["NVDA"] = Decimal("2")
        mine = self.alpaca.rest("NVDA", 142.5, tag="by-hand-")
        row = self.copy(2.0, 0)[0]
        self.assertEqual(mine["status"], "new")
        self.assertEqual(row["status"], "rejected")  # Alpaca's own answer: the shares are promised to that order
        self.assertIn("insufficient qty", row["why"])

    def test_clear_stops_says_how_many_it_cancelled(self):
        self.alpaca.positions["NVDA"] = Decimal("2")
        self.alpaca.rest("NVDA", 142.5)
        self.assertEqual(alpaca_paper.clear_stops("NVDA"), 1)
        self.assertEqual(alpaca_paper.clear_stops("NVDA"), 0)


class BookCase(DeskCase):
    """A stock book of 100,000 to trade in, and the link to it."""

    def setUp(self):
        super().setUp()
        quotes = mock.patch.object(store, "quotes", side_effect=lambda t: {x: {"price": None} for x in t})
        quotes.start()
        self.addCleanup(quotes.stop)
        self.pid = self.new_book("stocks")

    def paper(self, side="buy", ticker="NVDA", quantity=3.3333, price=150.0, portfolio=None):
        stop, target = (0.95, 1.1) if side == "buy" else (1.05, 0.9)
        return portfolios.record_trade({"portfolio": portfolio or self.pid, "ticker": ticker, "side": side, "quantity": quantity,
                                        "price": price, "stop": price * stop, "target": price * target, "note": "from a test"})

    def new_book(self, rule, cash=100000):
        return portfolios.create({"name": f"{rule} {uuid.uuid4().hex[:12]}", "rule": rule, "cash": cash})["active"]

    def link(self):
        alpaca_paper.save_prefs({"portfolio": self.pid})
        alpaca_paper.save_prefs({"enabled": True})

    def copied(self):
        """Send the next queued trade to the made-up broker."""
        return alpaca_paper.handle(alpaca_paper._queue.get_nowait())


class LinkTest(BookCase):
    def test_nothing_is_copied_until_the_link_is_switched_on(self):
        self.paper()
        self.assertTrue(alpaca_paper._queue.empty())
        self.assertEqual(self.alpaca.calls, [])

    def test_a_trade_in_the_linked_book_is_queued_with_the_position_before_and_after(self):
        self.link()
        self.paper()
        self.paper(side="sell", quantity=1.3333)
        first, second = alpaca_paper._queue.get_nowait(), alpaca_paper._queue.get_nowait()
        self.assertEqual((first["ticker"], first["before"], first["after"], first["price"]), ("NVDA", 0.0, 3.3333, 150.0))
        self.assertAlmostEqual(second["before"], 3.3333)
        self.assertAlmostEqual(second["after"], 2.0)
        self.assertEqual(alpaca_paper.handle(first)[0]["status"], "filled")

    def test_another_book_and_a_coin_are_not_queued(self):
        self.link()
        other = self.new_book("any")
        self.paper(portfolio=other)
        alpaca_paper.save_prefs({"portfolio": other})
        self.paper(side="sell", ticker="BTC-USD", quantity=0.0125, price=60000.0, portfolio=other)
        self.assertTrue(alpaca_paper._queue.empty())

    def test_switching_off_stops_the_copies(self):
        self.link()
        alpaca_paper.save_prefs({"enabled": False})
        self.paper()
        self.assertTrue(alpaca_paper._queue.empty())

    def test_it_cannot_be_switched_on_without_keys(self):
        self.keys = ("", "")
        alpaca_paper.save_prefs({"portfolio": self.pid})
        with self.assertRaisesRegex(ValueError, "ALPACA_PAPER_API_KEY"):
            alpaca_paper.save_prefs({"enabled": True})
        self.assertFalse(alpaca_paper.prefs()["enabled"])

    def test_it_cannot_be_switched_on_with_a_key_alpaca_refuses(self):
        self.alpaca.bad_key = True
        alpaca_paper.save_prefs({"portfolio": self.pid})
        with self.assertRaisesRegex(ValueError, "refused the paper key"):
            alpaca_paper.save_prefs({"enabled": True})
        self.assertFalse(alpaca_paper.prefs()["enabled"])

    def test_it_cannot_be_switched_on_before_a_book_is_chosen(self):
        with self.assertRaisesRegex(ValueError, "Choose the portfolio"):
            alpaca_paper.save_prefs({"enabled": True})

    def test_a_coins_only_book_cannot_be_linked(self):
        coins = self.new_book("crypto")
        with self.assertRaisesRegex(ValueError, "coins only"):
            alpaca_paper.save_prefs({"portfolio": coins})

    def test_copy_open_queues_only_what_alpaca_lacks_and_can_take(self):
        self.paper()  # opened while the link was off
        self.paper(ticker="AAPL", quantity=2.0, price=200.0)
        self.paper(ticker="ZZZZ", quantity=10.0, price=5.0)  # not on Alpaca
        self.paper(side="sell", ticker="PENNY", quantity=0.6, price=0.5)  # a short of under one share
        self.link()
        self.alpaca.positions["AAPL"] = Decimal("2")  # already there
        self.assertEqual(alpaca_paper.copy_open(), 1)
        event = alpaca_paper._queue.get_nowait()
        self.assertEqual((event["ticker"], event["before"], event["after"], event["price"]), ("NVDA", 0.0, 3.3333, 150.0))
        self.assertEqual(alpaca_paper.handle(event)[0]["status"], "filled")
        self.assertEqual(alpaca_paper.copy_open(), 0)  # a second press sends nothing more

    def test_copy_open_needs_the_link_on(self):
        self.paper()
        with self.assertRaisesRegex(ValueError, "Switch the link on"):
            alpaca_paper.save_prefs({"copyOpen": True})
        self.assertTrue(alpaca_paper._queue.empty())

    def test_a_copy_that_blows_up_leaves_the_paper_trade_standing(self):
        self.link()
        with mock.patch.object(alpaca_paper, "on_trade", side_effect=RuntimeError("boom")), mock.patch("builtins.print"):
            data = self.paper()
        self.assertEqual([p["ticker"] for p in data["positions"]], ["NVDA"])


class OverviewTest(BookCase):
    def test_totals_add_up_the_fills_and_the_gap_to_paper(self):
        self.copy(0, 3.3333)
        self.copy(0, -3.0, ticker="AAPL", price=200.0)
        self.copy(0, 10.0, ticker="ZZZZ", price=5.0)
        self.alpaca.refuse = True
        self.copy(0, 3.3333)
        t = alpaca_paper.totals(store.read_json(alpaca_paper.LOG, []))
        self.assertEqual((t["orders"], t["filled"], t["skipped"], t["failed"]), (4, 2, 1, 1))
        self.assertAlmostEqual(t["gapPct"], 0.1)
        self.assertAlmostEqual(t["gapCost"], 0.001 * (3.3333 * 150 + 3.0 * 200), places=3)

    def test_the_paper_book_is_laid_beside_the_alpaca_account(self):
        self.link()
        self.paper()
        self.paper(ticker="AAPL", quantity=2.0, price=200.0)
        self.paper(ticker="ZZZZ", quantity=10.0, price=5.0)
        self.paper(side="sell", ticker="PENNY", quantity=0.6, price=0.5)
        self.copied()  # only the NVDA long reaches Alpaca
        self.alpaca.positions["NVDA"] = Decimal("2")  # and somebody sold part of it there
        self.alpaca.positions["BRK.B"] = Decimal("1")
        view = alpaca_paper.overview()
        self.assertEqual({r["ticker"] or r["symbol"]: r["state"] for r in view["compare"]},
                         {"NVDA": "size differs", "AAPL": "paper only", "ZZZZ": "not on Alpaca", "PENNY": "under one share", "BRK.B": "alpaca only"})
        self.assertEqual((view["account"]["equity"], view["account"]["positions"], view["account"]["openPnl"]), (100000.0, 2, 3.0))
        self.assertTrue(view["enabled"])

    def test_a_short_copied_in_whole_shares_counts_as_copied(self):
        self.link()
        self.paper(side="sell", quantity=3.5047)
        self.copied()
        row = alpaca_paper.overview()["compare"][0]
        self.assertEqual((row["state"], row["paperQty"], row["alpacaQty"]), ("copied", -3.5047, -3.0))

    def test_without_keys_the_overview_asks_alpaca_nothing(self):
        self.keys = ("", "")
        view = alpaca_paper.overview()
        self.assertEqual((view["configured"], view["enabled"], view["account"]), (False, False, None))
        self.assertEqual(self.alpaca.calls, [])

    def test_a_refused_key_is_reported_in_the_overview(self):
        self.alpaca.bad_key = True
        self.assertIn("request is not authorized", alpaca_paper.overview()["error"])

    def test_only_books_that_can_hold_stocks_are_offered(self):
        coins = self.new_book("crypto")
        self.assertNotIn(coins, [b["id"] for b in alpaca_paper.overview()["books"]])

    def test_a_deleted_book_switches_the_link_off_in_the_overview(self):
        self.link()
        self.new_book("stocks")
        portfolios.delete(self.pid)
        view = alpaca_paper.overview()
        self.assertEqual((view["enabled"], view["portfolio"]), (False, None))

    def test_the_overview_never_carries_the_key_or_the_secret(self):
        self.link()
        text = json.dumps(alpaca_paper.overview())
        self.assertNotIn("paper-key", text)
        self.assertNotIn("paper-secret", text)


if __name__ == "__main__":
    unittest.main()
