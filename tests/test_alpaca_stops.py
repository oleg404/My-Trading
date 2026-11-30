"""Offline tests for the stops the desk keeps on Alpaca (tradingagents/dashboard/alpaca_stops.py): which positions
get a stop order, at what price and size, when it is replaced, what happens when Alpaca says no, and how the panel
tells a position that Alpaca closed from one that was never copied. No network and no keys: the made-up broker of
test_alpaca_paper.py.

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../tests/test_alpaca_stops.py -v
"""

import unittest
from decimal import Decimal
from unittest import mock

from test_alpaca_paper import BookCase  # sets the temp desk folder and the import path before the desk loads

import alpaca_paper  # noqa: E402
import alpaca_stops  # noqa: E402
import portfolios  # noqa: E402


class StopCase(BookCase):
    """A linked stock book. long() and short() open a paper position and copy it; the plan's stop sits 5% away."""

    def setUp(self):
        super().setUp()
        alpaca_stops.forget()
        self.link()

    def long(self, ticker="NVDA", quantity=3.3333, price=150.0, copied=True):
        self.paper(ticker=ticker, quantity=quantity, price=price)
        return self.copied() if copied else None

    def short(self, ticker="AAPL", quantity=3.5, price=200.0):
        self.paper(side="sell", ticker=ticker, quantity=quantity, price=price)
        return self.copied()

    def move_stop(self, stop, ticker="NVDA"):
        held = next(p for p in portfolios.book(self.pid)["positions"] if p["ticker"] == ticker)
        portfolios.set_plan({"ticker": ticker, "stop": stop, "target": held["target"]})

    def resting(self, symbol=None):
        return [{k: o[k] for k in ("symbol", "qty", "side", "type", "time_in_force", "stop_price")} for o in self.alpaca.stops(symbol)]


class SyncTest(StopCase):
    def test_a_copied_long_gets_a_sell_stop_at_the_plans_stop(self):
        self.long()
        done = alpaca_stops.sync()
        self.assertEqual(self.resting(), [{"symbol": "NVDA", "qty": "3.3333", "side": "sell", "type": "stop", "time_in_force": "day", "stop_price": "142.5"}])
        self.assertEqual(done, [{"ticker": "NVDA", "symbol": "NVDA", "level": "142.5", "qty": "3.3333", "status": "set"}])

    def test_the_stop_order_carries_the_desks_tag_and_may_only_close(self):
        self.long()
        alpaca_stops.sync()
        order = self.sent("stop")[0]
        self.assertTrue(order["client_order_id"].startswith(alpaca_paper.STOP_TAG))
        self.assertEqual(order["position_intent"], "sell_to_close")

    def test_whole_shares_get_a_stop_that_stays_until_cancelled(self):
        self.long(ticker="AAPL", quantity=3.0, price=200.0)
        alpaca_stops.sync()
        self.assertEqual((self.resting()[0]["qty"], self.resting()[0]["time_in_force"]), ("3", "gtc"))

    def test_a_short_gets_a_buy_stop_for_the_shares_alpaca_holds(self):
        self.short()  # 3.5 on paper, 3 on Alpaca
        alpaca_stops.sync()
        self.assertEqual(self.resting(), [{"symbol": "AAPL", "qty": "3", "side": "buy", "type": "stop", "time_in_force": "gtc", "stop_price": "210"}])
        self.assertEqual(self.sent("stop")[0]["position_intent"], "buy_to_close")

    def test_nothing_is_sent_once_alpaca_has_the_stop(self):
        self.long()
        alpaca_stops.sync()
        self.assertEqual(alpaca_stops.sync(), [])
        self.assertEqual(len(self.sent("stop")), 1)

    def test_a_stop_the_desk_moved_is_replaced_on_alpaca(self):
        self.long()
        alpaca_stops.sync()
        self.move_stop(150.0)  # what the profit guard does: the stop goes to the entry
        alpaca_stops.sync()
        self.assertEqual([o["stop_price"] for o in self.sent("stop")], ["142.5", "150"])
        self.assertEqual([o["stop_price"] for o in self.resting()], ["150"])  # the old one is gone

    def test_a_topped_up_position_gets_a_stop_for_all_of_it(self):
        self.long(ticker="AAPL", quantity=3.0, price=200.0)
        alpaca_stops.sync()
        self.paper(ticker="AAPL", quantity=2.0, price=200.0)
        self.copied()
        alpaca_stops.sync()
        self.assertEqual([o["qty"] for o in self.resting()], ["5"])

    def test_the_price_is_rounded_to_the_cent(self):
        self.long()
        self.move_stop(141.12649)
        alpaca_stops.sync()
        self.assertEqual(self.resting()[0]["stop_price"], "141.13")
        self.assertEqual(alpaca_stops.sync(), [])  # 141.13 on Alpaca is the plan's stop: nothing to change

    def test_a_stock_under_a_dollar_is_priced_to_a_hundredth_of_a_cent(self):
        self.assertEqual(alpaca_stops.level(0.473456), Decimal("0.4735"))
        self.assertEqual(alpaca_stops.level(141.12649), Decimal("141.13"))

    def test_a_day_stop_that_expired_is_placed_again(self):
        self.long()
        alpaca_stops.sync()
        self.alpaca.expire("NVDA")  # the session closed: a stop on a fraction of a share lasts one day
        self.assertEqual(alpaca_stops.sync()[0]["status"], "set")
        self.assertEqual(len(self.resting()), 1)

    def test_a_position_alpaca_does_not_hold_gets_no_stop(self):
        self.long(copied=False)
        self.assertEqual(alpaca_stops.sync(), [])
        self.assertEqual(self.sent("stop"), [])

    def test_no_stop_is_set_against_a_position_on_the_other_side(self):
        self.long(copied=False)
        self.alpaca.positions["NVDA"] = Decimal("-3")
        alpaca_stops.sync()
        self.assertEqual(self.sent("stop"), [])

    def test_a_position_that_is_only_on_alpaca_is_left_alone(self):
        self.alpaca.positions["AAPL"] = Decimal("2")
        alpaca_stops.sync()
        self.assertEqual(self.sent("stop"), [])

    def test_no_stop_is_placed_while_an_order_of_the_desks_is_still_open(self):
        self.long(ticker="AAPL", quantity=3.0, price=200.0)
        self.alpaca.closed = True
        self.paper(ticker="AAPL", quantity=2.0, price=200.0)
        self.copied()  # the top-up waits for the open; a stop beside it would be refused as a wash trade
        self.assertEqual(alpaca_stops.sync(), [])
        self.assertEqual(self.resting(), [])
        self.alpaca.open_market()
        alpaca_stops.sync()
        self.assertEqual([o["qty"] for o in self.resting()], ["5"])

    def test_nothing_is_asked_while_the_link_is_off(self):
        self.long()
        alpaca_paper.save_prefs({"enabled": False})
        before = len(self.alpaca.calls)
        self.assertEqual(alpaca_stops.sync(), [])
        self.assertEqual(len(self.alpaca.calls), before)

    def test_nothing_is_asked_without_keys(self):
        self.long()
        self.keys = ("", "")
        before = len(self.alpaca.calls)
        self.assertEqual(alpaca_stops.sync(), [])
        self.assertEqual(len(self.alpaca.calls), before)

    def test_the_stop_is_set_as_soon_as_the_trade_is_copied(self):
        self.paper()
        waiting = [alpaca_paper._queue.get_nowait()]

        class Once:
            def get(self):
                if waiting:
                    return waiting.pop()
                raise KeyboardInterrupt  # ends the worker's endless loop

        with mock.patch.object(alpaca_paper, "_queue", Once()), self.assertRaises(KeyboardInterrupt):
            alpaca_paper._drain()
        self.assertEqual([o["stop_price"] for o in self.resting()], ["142.5"])


class RefusalTest(StopCase):
    def test_a_refused_stop_is_announced_once_and_asked_again_only_when_it_moves(self):
        self.long()
        self.alpaca.refuse_stop = True
        with mock.patch.object(alpaca_paper, "notify") as said:
            first = alpaca_stops.sync()
            self.assertEqual(alpaca_stops.sync(), [])
            said.assert_called_once()
            self.assertIn("NVDA", said.call_args[0][0])
            self.assertIn("greater than base price", said.call_args[0][1])
        self.assertEqual((first[0]["status"], len(self.sent("stop"))), ("refused", 1))
        self.alpaca.refuse_stop = False
        self.move_stop(140.0)
        self.assertEqual(alpaca_stops.sync()[0]["status"], "set")
        self.assertEqual([o["stop_price"] for o in self.resting()], ["140"])

    def test_an_unreachable_broker_is_tried_again_the_next_minute(self):
        self.long()
        self.alpaca.down = True
        with mock.patch.object(alpaca_paper, "notify") as said:
            self.assertEqual(alpaca_stops.sync(), [])
            said.assert_not_called()
        self.alpaca.down = False
        self.assertEqual(alpaca_stops.sync()[0]["status"], "set")

    def test_one_refusal_does_not_stop_the_next_positions_stop(self):
        self.long()
        self.long(ticker="AAPL", quantity=3.0, price=200.0)
        real = self.alpaca.__call__

        def picky(method, url, headers, data):
            self.alpaca.refuse_stop = bool(data) and b"NVDA" in data
            return real(method, url, headers, data)

        with mock.patch.object(alpaca_paper, "_send", picky), mock.patch.object(alpaca_paper, "notify"):
            done = alpaca_stops.sync()
        self.assertEqual({d["ticker"]: d["status"] for d in done}, {"NVDA": "refused", "AAPL": "set"})


class PanelTest(StopCase):
    def rows(self):
        alpaca_paper._cache.clear()
        return {r["ticker"] or r["symbol"]: r for r in alpaca_stops.beside(alpaca_paper.overview())["compare"]}

    def test_each_position_shows_the_plans_stop_beside_alpacas(self):
        self.long()
        self.long(ticker="AAPL", quantity=3.0, price=200.0)
        self.assertEqual({k: r["stop"] for k, r in self.rows().items()}, {"NVDA": "missing", "AAPL": "missing"})
        alpaca_stops.sync()
        self.move_stop(195.0, ticker="AAPL")
        rows = self.rows()
        self.assertEqual({k: r["stop"] for k, r in rows.items()}, {"NVDA": "set", "AAPL": "differs"})
        self.assertEqual((rows["NVDA"]["paperStop"], rows["NVDA"]["alpacaStop"]), (142.5, 142.5))
        self.assertEqual((rows["AAPL"]["paperStop"], rows["AAPL"]["alpacaStop"]), (195.0, 190.0))

    def test_a_refused_stop_shows_alpacas_reason(self):
        self.long()
        self.alpaca.refuse_stop = True
        with mock.patch.object(alpaca_paper, "notify"):
            alpaca_stops.sync()
        row = self.rows()["NVDA"]
        self.assertEqual(row["stop"], "refused")
        self.assertIn("greater than base price", row["stopWhy"])

    def test_a_position_alpaca_does_not_hold_has_no_stop_state(self):
        self.long(copied=False)
        row = self.rows()["NVDA"]
        self.assertEqual((row["state"], row["paperStop"], row["stop"], row["alpacaStop"]), ("paper only", 142.5, None, None))

    def test_a_position_closed_on_alpaca_is_told_apart_from_one_never_copied(self):
        self.long()
        self.long(ticker="AAPL", quantity=3.0, price=200.0, copied=False)
        alpaca_stops.sync()
        self.alpaca.trigger("NVDA")  # its stop on Alpaca was reached; the paper book still holds it
        self.assertEqual({k: r["state"] for k, r in self.rows().items()}, {"NVDA": "closed on Alpaca", "AAPL": "paper only"})

    def test_a_close_on_alpaca_is_announced_once(self):
        self.long()
        self.long(ticker="AAPL", quantity=3.0, price=200.0, copied=False)
        alpaca_stops.sync()
        self.alpaca.trigger("NVDA")
        with mock.patch.object(alpaca_paper, "notify") as said:
            alpaca_stops.sync()
            alpaca_stops.sync()
            said.assert_called_once()
            self.assertIn("NVDA", said.call_args[0][0])

    def test_an_order_still_waiting_for_the_open_is_not_called_closed(self):
        self.alpaca.closed = True
        self.long()  # sent, not filled: Alpaca holds nothing yet
        with mock.patch.object(alpaca_paper, "notify") as said:
            alpaca_stops.sync()
            said.assert_not_called()
        self.assertEqual(self.rows()["NVDA"]["state"], "paper only")

    def test_an_overview_with_no_account_is_passed_through(self):
        self.keys = ("", "")
        view = alpaca_paper.overview()
        self.assertEqual(alpaca_stops.beside(dict(view)), view)

    def test_the_skipped_close_says_alpaca_may_have_closed_it_already(self):
        self.long()
        alpaca_stops.sync()
        self.alpaca.trigger("NVDA")
        row = self.copy(3.3333, 0)[0]
        self.assertEqual(row["status"], "skipped")
        self.assertIn("its stop on Alpaca", row["why"])


if __name__ == "__main__":
    unittest.main()
