"""Offline tests for the stops the desk keeps on Bybit (tradingagents/dashboard/bybit_stops.py): which positions get
one, at what price, when it is sent again, what happens when Bybit says no, and how the panel tells a position that
Bybit closed from one that was never copied. No network and no keys: the made-up exchange of test_bybit_demo.py.

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../tests/test_bybit_stops.py -v
"""

import unittest
from decimal import Decimal
from unittest import mock

from test_bybit_demo import BookCase  # sets the temp desk folder and the import path before the desk loads

import bybit_demo  # noqa: E402
import bybit_stops  # noqa: E402
import portfolios  # noqa: E402


class StopCase(BookCase):
    """A linked coin book. short() opens a paper short and copies it; its plan's stop sits 5% above the price."""

    def setUp(self):
        super().setUp()
        bybit_stops.forget()
        self.link()

    def short(self, ticker="BTC-USD", quantity=0.012, price=60000.0, copied=True):
        self.paper(ticker=ticker, quantity=quantity, price=price)
        event = bybit_demo._queue.get_nowait()
        return bybit_demo.handle(event) if copied else None

    def move_stop(self, stop, ticker="BTC-USD"):
        held = next(p for p in portfolios.book(self.pid)["positions"] if p["ticker"] == ticker)
        portfolios.set_plan({"ticker": ticker, "stop": stop, "target": held["target"]})


class SyncTest(StopCase):
    def test_a_copied_short_gets_its_plans_stop_on_bybit(self):
        self.short()
        done = bybit_stops.sync()
        self.assertEqual(self.bybit.stop_calls, [{"category": "linear", "symbol": "BTCUSDT", "tpslMode": "Full", "positionIdx": 0,
                                                  "stopLoss": "63000", "slTriggerBy": "MarkPrice"}])
        self.assertEqual(done, [{"ticker": "BTC-USD", "symbol": "BTCUSDT", "level": "63000", "status": "set"}])

    def test_nothing_is_sent_once_bybit_has_the_stop(self):
        self.short()
        bybit_stops.sync()
        self.assertEqual(bybit_stops.sync(), [])
        self.assertEqual(len(self.bybit.stop_calls), 1)

    def test_a_stop_the_desk_moved_is_moved_on_bybit(self):
        self.short()
        bybit_stops.sync()
        self.move_stop(60000.0)  # what the profit guard does: the stop goes to the entry
        bybit_stops.sync()
        self.assertEqual([c["stopLoss"] for c in self.bybit.stop_calls], ["63000", "60000"])
        self.assertEqual(self.bybit.stops["BTCUSDT"], "60000")

    def test_the_price_is_rounded_to_the_markets_step(self):
        self.short(ticker="SOL-USD", quantity=2.0, price=200.0)
        self.move_stop(210.12649, ticker="SOL-USD")
        bybit_stops.sync()
        self.assertEqual(self.bybit.stop_calls[0]["stopLoss"], "210.13")
        self.assertEqual(bybit_stops.sync(), [])  # 210.13 on Bybit is the plan's stop: nothing to change

    def test_a_cheap_coins_stop_is_priced_per_lot(self):
        self.short(ticker="BONK-USD", quantity=1200000.0, price=0.00002)
        bybit_stops.sync()
        self.assertEqual((self.bybit.stop_calls[0]["symbol"], self.bybit.stop_calls[0]["stopLoss"]), ("1000BONKUSDT", "0.021"))

    def test_a_long_gets_its_stop_too(self):
        self.paper(side="buy", ticker="SOL-USD", quantity=2.0, price=200.0)  # the fixture's levels are a short's: fix them
        bybit_demo.handle(bybit_demo._queue.get_nowait())
        portfolios.set_plan({"ticker": "SOL-USD", "stop": 190.0, "target": 230.0})
        bybit_stops.sync()
        self.assertEqual(self.bybit.stops, {"SOLUSDT": "190"})

    def test_a_position_the_demo_account_does_not_hold_gets_no_stop(self):
        self.short(copied=False)
        self.assertEqual(bybit_stops.sync(), [])
        self.assertEqual(self.bybit.stop_calls, [])

    def test_no_stop_is_set_against_a_position_on_the_other_side(self):
        self.short(copied=False)
        self.bybit.positions["BTCUSDT"] = Decimal("0.012")
        bybit_stops.sync()
        self.assertEqual(self.bybit.stop_calls, [])

    def test_a_position_that_is_only_on_bybit_is_left_alone(self):
        self.bybit.positions["SOLUSDT"] = Decimal("-2")
        bybit_stops.sync()
        self.assertEqual(self.bybit.stop_calls, [])

    def test_nothing_is_asked_while_the_link_is_off(self):
        self.short()
        bybit_demo.save_prefs({"enabled": False})
        before = len(self.bybit.calls)
        self.assertEqual(bybit_stops.sync(), [])
        self.assertEqual(len(self.bybit.calls), before)

    def test_nothing_is_asked_without_keys(self):
        self.short()
        self.keys = ("", "")
        before = len(self.bybit.calls)
        self.assertEqual(bybit_stops.sync(), [])
        self.assertEqual(len(self.bybit.calls), before)

    def test_stop_requests_go_only_to_the_demo_address(self):
        self.short()
        bybit_stops.sync()
        sent = [c for c in self.bybit.calls if c["url"].endswith("/v5/position/trading-stop")]
        self.assertEqual([c["url"] for c in sent], ["https://api-demo.bybit.com/v5/position/trading-stop"])
        self.assertIn("X-BAPI-SIGN", sent[0]["headers"])

    def test_the_stop_is_set_as_soon_as_the_trade_is_copied(self):
        self.paper()
        waiting = [bybit_demo._queue.get_nowait()]

        class Once:
            def get(self):
                if waiting:
                    return waiting.pop()
                raise KeyboardInterrupt  # ends the worker's endless loop

        with mock.patch.object(bybit_demo, "_queue", Once()), self.assertRaises(KeyboardInterrupt):
            bybit_demo._drain()
        self.assertEqual(self.bybit.stops, {"BTCUSDT": "63000"})


class RefusalTest(StopCase):
    def test_a_refused_stop_is_announced_once_and_asked_again_only_when_it_moves(self):
        self.short()
        self.bybit.refuse_stop = True
        with mock.patch.object(bybit_demo, "notify") as said:
            first = bybit_stops.sync()
            self.assertEqual(bybit_stops.sync(), [])
            said.assert_called_once()
            self.assertIn("BTC-USD", said.call_args[0][0])
            self.assertIn("higher than the base price", said.call_args[0][1])
        self.assertEqual((first[0]["status"], len(self.bybit.stop_calls)), ("refused", 1))
        self.bybit.refuse_stop = False
        self.move_stop(61000.0)
        self.assertEqual(bybit_stops.sync()[0]["status"], "set")
        self.assertEqual(self.bybit.stops, {"BTCUSDT": "61000"})

    def test_bybit_saying_the_stop_is_already_there_counts_as_set(self):
        self.short()
        bybit_demo.account()  # the desk's last look at the account: no stop yet
        self.bybit.stops["BTCUSDT"] = "63000"
        with mock.patch.object(bybit_demo, "notify") as said:
            self.assertEqual(bybit_stops.sync()[0]["status"], "set")
            said.assert_not_called()

    def test_an_unreachable_exchange_is_tried_again_the_next_minute(self):
        self.short()
        self.bybit.down = True
        bybit_demo._cache.pop("account", None)
        with mock.patch.object(bybit_demo, "notify") as said:
            self.assertEqual(bybit_stops.sync(), [])
            said.assert_not_called()
        self.bybit.down = False
        self.assertEqual(bybit_stops.sync()[0]["status"], "set")

    def test_one_refusal_does_not_stop_the_next_positions_stop(self):
        self.short()
        self.short(ticker="SOL-USD", quantity=2.0, price=200.0)
        real = self.bybit.__call__

        def picky(method, url, headers, data):
            self.bybit.refuse_stop = bool(data) and b"BTCUSDT" in data
            return real(method, url, headers, data)

        with mock.patch.object(bybit_demo, "_send", picky), mock.patch.object(bybit_demo, "notify"):
            done = bybit_stops.sync()
        self.assertEqual({d["ticker"]: d["status"] for d in done}, {"BTC-USD": "refused", "SOL-USD": "set"})


class PanelTest(StopCase):
    def rows(self):
        bybit_demo._cache.pop("account", None)
        return {r["ticker"] or r["symbol"]: r for r in bybit_stops.beside(bybit_demo.overview())["compare"]}

    def test_each_position_shows_the_plans_stop_beside_bybits(self):
        self.short()
        self.short(ticker="SOL-USD", quantity=2.0, price=200.0)
        self.short(ticker="BONK-USD", quantity=1200000.0, price=0.00002)
        self.assertEqual({k: r["stop"] for k, r in self.rows().items()}, {"BTC-USD": "missing", "SOL-USD": "missing", "BONK-USD": "missing"})
        bybit_stops.sync()
        self.move_stop(205.0, ticker="SOL-USD")
        rows = self.rows()
        self.assertEqual({k: r["stop"] for k, r in rows.items()}, {"BTC-USD": "set", "SOL-USD": "differs", "BONK-USD": "set"})
        self.assertEqual((rows["BTC-USD"]["paperStop"], rows["BTC-USD"]["demoStop"]), (63000.0, 63000.0))
        self.assertEqual((rows["SOL-USD"]["paperStop"], rows["SOL-USD"]["demoStop"]), (205.0, 210.0))
        self.assertAlmostEqual(rows["BONK-USD"]["demoStop"], 0.000021)  # per coin, like the plan

    def test_a_refused_stop_shows_bybits_reason(self):
        self.short()
        self.bybit.refuse_stop = True
        with mock.patch.object(bybit_demo, "notify"):
            bybit_stops.sync()
        row = self.rows()["BTC-USD"]
        self.assertEqual(row["stop"], "refused")
        self.assertIn("higher than the base price", row["stopWhy"])

    def test_a_position_bybit_does_not_hold_has_no_stop_state(self):
        self.short(copied=False)
        row = self.rows()["BTC-USD"]
        self.assertEqual((row["state"], row["paperStop"], row["stop"], row["demoStop"]), ("paper only", 63000.0, None, None))

    def test_a_position_closed_on_bybit_is_told_apart_from_one_never_copied(self):
        self.short()
        self.short(ticker="SOL-USD", quantity=2.0, price=200.0, copied=False)
        self.bybit.positions["BTCUSDT"] = Decimal(0)  # its stop on Bybit was reached; the paper book still holds it
        self.assertEqual({k: r["state"] for k, r in self.rows().items()}, {"BTC-USD": "closed on Bybit", "SOL-USD": "paper only"})

    def test_a_close_on_bybit_is_announced_once(self):
        self.short()
        self.short(ticker="SOL-USD", quantity=2.0, price=200.0, copied=False)
        bybit_stops.sync()
        self.bybit.positions["BTCUSDT"] = Decimal(0)
        with mock.patch.object(bybit_demo, "notify") as said:
            bybit_stops.sync()
            bybit_demo._cache.pop("account", None)
            bybit_stops.sync()
            said.assert_called_once()
            self.assertIn("BTC-USD", said.call_args[0][0])

    def test_an_overview_with_no_account_is_passed_through(self):
        self.keys = ("", "")
        view = bybit_demo.overview()
        self.assertEqual(bybit_stops.beside(dict(view)), view)

    def test_the_skipped_close_says_bybit_may_have_closed_it_already(self):
        self.short()
        self.bybit.positions["BTCUSDT"] = Decimal(0)
        row = self.copy(-0.012, 0)[0]
        self.assertEqual(row["status"], "skipped")
        self.assertIn("its stop on Bybit", row["why"])


if __name__ == "__main__":
    unittest.main()
