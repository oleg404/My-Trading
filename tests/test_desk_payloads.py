"""Offline tests for what the desk page is sent (tradingagents/dashboard/payload.py, store.py, workflows.py): the
report list read once and re-read only where a report changed, an unchanged answer sent as "not modified", large
answers compressed, and workflow passes sent as summaries with the full pass on request. No model, no network.

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../tests/test_desk_payloads.py -v
"""

import gzip
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOME = tempfile.mkdtemp(prefix="desk-payloads-")
os.environ["TRADINGAGENTS_HOME"] = HOME
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tradingagents" / "dashboard"))

import benchmark  # noqa: E402
import payload  # noqa: E402
import store  # noqa: E402
import workflows  # noqa: E402


def write_report(name: str, rating: str = "Buy") -> Path:
    folder = store.results_dir() / "reports" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "complete_report.md").write_text(f"- Rating: {rating}\n- Generated: {name[-15:]}\n")
    return folder


class ReportListTest(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(store.results_dir() / "reports", ignore_errors=True)

    def test_the_list_is_read_once_and_follows_every_change(self):
        write_report("NVDA_20261201_100000")
        write_report("SOL-USD_20261202_100000")
        self.assertEqual(len(store.list_reports()), 2)
        real = store.read_report
        with mock.patch.object(store, "read_report", side_effect=real) as reads:
            self.assertEqual(len(store.list_reports()), 2)
            self.assertEqual(reads.call_count, 0)  # nothing changed, nothing re-read
            write_report("NVDA_20261201_100000", "Strong Sell")
            write_report("ETH-USD_20261203_100000")
            listed = {r["name"]: r for r in store.list_reports()}
            self.assertEqual(reads.call_count, 2)  # only the changed and the new one
        self.assertEqual(listed["NVDA_20261201_100000"]["rating"], "Strong Sell")
        self.assertEqual(len(listed), 3)
        shutil.rmtree(store.results_dir() / "reports" / "SOL-USD_20261202_100000")
        self.assertNotIn("SOL-USD_20261202_100000", {r["name"] for r in store.list_reports()})

    def test_newest_first_and_a_caller_cannot_change_the_saved_copy(self):
        write_report("NVDA_20261201_100000")
        write_report("AMD_20261203_100000")
        first = store.list_reports()
        self.assertEqual([r["ticker"] for r in first], ["AMD", "NVDA"])
        first[0]["rating"] = "changed by a caller"
        self.assertEqual(store.list_reports()[0]["rating"], "Buy")

    def test_a_report_still_being_written_shows_up_once_it_is_done(self):
        folder = store.results_dir() / "reports" / "TSLA_20261203_120000"
        folder.mkdir(parents=True)
        self.assertEqual(store.list_reports(), [])
        write_report("TSLA_20261203_120000")
        self.assertEqual([r["ticker"] for r in store.list_reports()], ["TSLA"])
        self.assertFalse(store.list_reports()[0]["html"])
        (folder / "complete_report.html").write_text("<p>page</p>")
        self.assertTrue(store.list_reports()[0]["html"])

    def test_the_version_moves_only_when_a_report_changes(self):
        write_report("NVDA_20261201_100000")
        v1 = store.reports_version()
        self.assertEqual(v1, store.reports_version())
        write_report("AMD_20261203_100000")
        v2 = store.reports_version()
        self.assertNotEqual(v1, v2)
        write_report("AMD_20261203_100000", "Hold and wait")
        self.assertNotEqual(v2, store.reports_version())


class EncodeTest(unittest.TestCase):
    def test_an_unchanged_answer_is_sent_as_not_modified(self):
        data = {"book": {"cash": 10.0}, "jobs": []}
        status, body, headers = payload.encode(data)
        self.assertEqual((status, json.loads(body)), (200, data))
        tag = headers["ETag"]
        self.assertEqual(payload.encode(data, if_none_match=tag)[:2], (304, b""))
        status, body, headers = payload.encode({"book": {"cash": 11.0}, "jobs": []}, if_none_match=tag)
        self.assertEqual(status, 200)
        self.assertNotEqual(headers["ETag"], tag)

    def test_a_large_answer_is_compressed_only_when_the_page_takes_it(self):
        data = {"reports": [{"summary": "the agents say underweight " * 20, "n": i} for i in range(200)]}
        status, body, headers = payload.encode(data, accept_encoding="gzip, deflate, br")
        self.assertEqual(headers.get("Content-Encoding"), "gzip")
        self.assertEqual(json.loads(gzip.decompress(body)), data)
        self.assertLess(len(body), len(json.dumps(data)) / 5)
        status, body, headers = payload.encode(data)
        self.assertNotIn("Content-Encoding", headers)
        self.assertEqual(json.loads(body), data)
        small = payload.encode({"ok": True}, accept_encoding="gzip")
        self.assertNotIn("Content-Encoding", small[2])

    def test_the_tag_is_the_same_compressed_or_not(self):
        data = {"rows": ["x" * 50] * 100}
        self.assertEqual(payload.encode(data)[2]["ETag"], payload.encode(data, accept_encoding="gzip")[2]["ETag"])


def decision(ticker, action, reason=None):
    return {"ticker": ticker, "action": action, "reason": reason, "why": "a long reason " * 30}


def a_run(rid, decisions, status="done"):
    return {"id": rid, "started": 1.0, "status": status, "opened": sum(d["action"] == "opened" for d in decisions),
            "closed": 0, "decisions": decisions, "notes": ["n"], "summary": "Claude's summary"}


class WorkflowRunsTest(unittest.TestCase):
    RUNS = [a_run("a" * 32, [decision("SOL-USD", "opened"), decision("ETH-USD", "skipped", "score")]),
            a_run("b" * 32, [decision("ADA-USD", "opened"), decision("XRP-USD", "closed"), decision("DOGE-USD", "added"),
                             decision("LTC-USD", "skipped", "score"), decision("BNB-USD", "skipped", "review")])]

    def test_the_latest_pass_is_whole_and_older_ones_keep_only_their_trades(self):
        slim = payload.slim_runs(self.RUNS)
        self.assertEqual(slim[0], self.RUNS[0])
        older = slim[1]
        self.assertEqual([d["ticker"] for d in older["decisions"]], ["ADA-USD", "XRP-USD", "DOGE-USD"])
        self.assertEqual(older["nDecisions"], 5)
        self.assertTrue(older["slim"])
        self.assertEqual(older["summary"], "Claude's summary")
        self.assertEqual(len(self.RUNS[1]["decisions"]), 5)  # the saved pass is not touched

    @mock.patch.object(workflows, "_outlook", return_value={})
    def test_the_overview_sends_summaries_and_the_whole_pass_comes_on_request(self, _outlook):
        wid = "c" * 32
        workflows._save({"id": wid, "name": "Coins", "market": "crypto", "portfolio": "", "enabled": False, "created": 1.0,
                         "runs": [dict(r) for r in self.RUNS], "lastRun": 1.0, "minScore": 50, "deploy": True})
        sent = next(w for w in workflows.overview()["workflows"] if w["id"] == wid)
        self.assertEqual(len(sent["runs"][1]["decisions"]), 3)
        whole = workflows.run_detail(wid, "b" * 32)
        self.assertEqual(len(whole["decisions"]), 5)
        with self.assertRaises(ValueError):
            workflows.run_detail(wid, "f" * 32)
        with self.assertRaises(ValueError):
            workflows.run_detail(wid, "../etc")


class WorkflowCardTest(unittest.TestCase):
    """What a workflow card shows before its next pass, and switching which workflow trades a shared book."""

    def setUp(self):
        for f in workflows.DIR.glob("*.json"):
            f.unlink()

    def doc(self, wid, enabled, portfolio="book1", name=None):
        w = {"id": wid, "name": name or f"wf {wid[0]}", "market": "crypto", "portfolio": portfolio, "enabled": enabled,
             "created": 1.0, "runs": [], "lastRun": None, "everyHours": 4.0, "minScore": 50, "maxPositions": 18, "deploy": True}
        workflows._save(w)
        return w

    def test_the_outlook_counts_its_positions_and_shows_the_bar_now(self):
        w = self.doc("a" * 32, True)
        book = {"name": "Coins", "cash": 9000.0, "trades": [], "positions": [
            {"ticker": "SOL-USD", "quantity": -5.0, "average_price": 100.0, "workflow": w["id"]},
            {"ticker": "ETH-USD", "quantity": 0.25, "average_price": 2000.0}]}
        quotes = {"SOL-USD": {"price": 100.0}, "ETH-USD": {"price": 2000.0}}
        ctx = {"barBump": 15, "streak": 4, "probesOff": "4 losses in a row: no probes until a trade wins"}
        import workflow_rules
        with mock.patch.object(workflow_rules.store, "quotes", return_value=quotes), \
                mock.patch.object(workflow_rules.lessons, "context", return_value=ctx), \
                mock.patch.object(workflow_rules, "no_room", return_value=None):
            out = workflow_rules.outlook(w, book, held="The stock market is closed until Mon 09:30; stock passes trade only while it is open.")
        self.assertEqual((out["mine"], out["max"], out["held"]), (1, 18, 2))
        self.assertEqual((out["bar"], out["bump"], out["streak"]), (65, 15, 4))
        self.assertEqual(out["investedPct"], round(1000 / (9000 - 500 + 500) * 100, 1))
        self.assertIn("closed until", out["holdBack"])
        self.assertIn("no probes", out["probesOff"])
        with mock.patch.object(workflow_rules.store, "quotes", return_value=quotes), \
                mock.patch.object(workflow_rules.lessons, "context", return_value={"barBump": 0}), \
                mock.patch.object(workflow_rules, "no_room", return_value="Coins is 95% invested, the desk's limit of 95%; nothing to study until a position closes."):
            out = workflow_rules.outlook(w, book, held=None)
        self.assertEqual(out["bar"], 50)
        self.assertIn("95% invested", out["holdBack"])

    def test_switch_turns_this_one_on_and_the_other_on_its_book_off(self):
        on = self.doc("a" * 32, True, name="ByBit every 3h")
        off = self.doc("b" * 32, False, name="Crypto every 6h")
        other_book = self.doc("c" * 32, True, portfolio="book2")
        with mock.patch.object(workflows, "_outlook", return_value={}):
            workflows.switch(off["id"])
        self.assertTrue(workflows._load(off["id"])["enabled"])
        self.assertIsNotNone(workflows._load(off["id"])["nextRun"])
        self.assertFalse(workflows._load(on["id"])["enabled"])
        self.assertIsNone(workflows._load(on["id"])["nextRun"])
        self.assertTrue(workflows._load(other_book["id"])["enabled"])  # another book is not touched


def closes(start_close: float, end_close: float) -> list[dict]:
    rows = [{"date": f"2026-11-{d:02d}", "close": start_close} for d in range(1, 31)]
    return rows + [{"date": "2026-12-01", "close": end_close}]


class RelativeMoveTest(unittest.TestCase):
    """The Study page's line: a ticker's 30-day move against BTC-USD (coins) or SPY (stocks)."""

    def history(self, table):
        return mock.patch.object(store, "price_history", lambda t, days=180: table.get(t, []))

    def test_a_coin_is_measured_against_btc_and_a_stock_against_spy(self):
        table = {"SOL-USD": closes(100, 90), "BTC-USD": closes(100, 88), "NVDA": closes(100, 103), "SPY": closes(100, 106)}
        with self.history(table):
            coin, stock = benchmark.for_ticker("SOL-USD"), benchmark.for_ticker("NVDA")
        self.assertEqual((coin["benchmark"], coin["result"]["excess_pts"]), ("BTC-USD", 2.0))
        self.assertIn("2.0 points ahead of its market", coin["text"])
        self.assertEqual((stock["benchmark"], stock["result"]["excess_pts"]), ("SPY", -3.0))
        self.assertIn("3.0 points behind its market", stock["text"])

    def test_the_benchmark_itself_and_a_new_listing_say_so(self):
        with self.history({"BTC-USD": closes(100, 95), "NEW": [{"date": "2026-11-28", "close": 5.0}]}):
            self.assertIn("its own market benchmark", benchmark.for_ticker("BTC-USD")["text"])
            new = benchmark.for_ticker("NEW")
        self.assertIsNone(new["result"])
        self.assertIn("Not enough price history", new["text"])


class SmallPriceTest(unittest.TestCase):
    """A sub-cent coin keeps its price: rounded to 4 decimals BTT (0.00000027) was sent as 0.0."""

    def test_prices_below_one_keep_six_significant_digits(self):
        self.assertEqual(store.price_value(0.000000269885), 0.000000269885)
        self.assertEqual(store.price_value(0.123456789), 0.123457)
        self.assertEqual(store.price_value(91234.56789), 91234.5679)
        self.assertEqual(store.price_value(0.0), 0.0)

    def test_chart_closes_of_a_sub_cent_coin_are_not_zero(self):
        import pandas as pd
        frame = pd.DataFrame({"Close": [0.0, 2.698854e-07, 3.1e-07]},
                             index=pd.to_datetime(["2026-12-03", "2026-12-04", "2026-12-05"]))
        self.assertEqual(store.closes_rows(frame), [{"date": "2026-12-04", "close": 2.69885e-07},
                                                    {"date": "2026-12-05", "close": 3.1e-07}])


if __name__ == "__main__":
    unittest.main()
