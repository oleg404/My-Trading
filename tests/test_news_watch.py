"""Offline tests for the news watch (tradingagents/dashboard/news_watch.py): once an hour the new headlines on what
the books hold go to Claude in one call, and a position Claude finds material news on has its review brought
forward to today, so the agents re-run and Claude holds it or closes half with the news in hand. No model, no
network.

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../tests/test_news_watch.py -v
"""

import os
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HOME = tempfile.mkdtemp(prefix="desk-news-watch-")
os.environ["TRADINGAGENTS_HOME"] = HOME
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tradingagents" / "dashboard"))

import checks  # noqa: E402
import claude_review  # noqa: E402
import lessons  # noqa: E402
import news_watch  # noqa: E402
import portfolios  # noqa: E402
import position_review  # noqa: E402
import store  # noqa: E402
import trader_skills  # noqa: E402

TODAY = date.today().isoformat()
IN_THREE = (date.today() + timedelta(days=portfolios.REVIEW_DAYS)).isoformat()
NOW = time.time()


def iso(hours_ago: float) -> str:
    return datetime.fromtimestamp(NOW - hours_ago * 3600, timezone.utc).isoformat()


def item(id_, ticker, hours_ago=0.5, title="headline", touches=None):
    return {"id": id_, "ticker": ticker, "time": iso(hours_ago), "title": title, "summary": "s", "source": "Yahoo Finance",
            "kind": "headline", "tags": [], "touches": touches or [ticker]}


def news_data(*items, moves=()):
    return {"status": "done", "error": "", "at": NOW, "data": {"items": list(items), "moves": list(moves), "notes": []}}


class PureTest(unittest.TestCase):
    def test_only_unseen_headlines_from_the_last_hours_on_open_tickers_count(self):
        data = {"items": [item("a", "CRWD"), item("b", "CRWD", hours_ago=5), item("c", "NOW"), item("d", "TSN"),
                          item("e", "XYZ", touches=["XYZ", "CRWD"]), {"id": "f", "ticker": "CRWD", "time": "bad"}]}
        out = news_watch.fresh_items(data, {"CRWD", "TSN"}, {"d": NOW}, NOW)
        self.assertEqual({t: [i["id"] for i in v] for t, v in out.items()}, {"CRWD": ["a", "e"]})

    def test_a_position_already_due_under_review_reviewed_or_flagged_today_is_not_brought_forward(self):
        base = {"review_by": IN_THREE}
        self.assertTrue(news_watch.eligible(base, TODAY))
        for extra in ({"review_by": TODAY}, {"review_run": {"job": "j"}}, {"review_date": TODAY}, {"news": {"date": TODAY}}):
            self.assertFalse(news_watch.eligible({**base, **extra}, TODAY), extra)
        self.assertTrue(news_watch.eligible({**base, "news": {"date": "2026-01-01"}}, TODAY))

    def test_claude_sees_the_side_the_move_and_the_headlines(self):
        f = news_watch.facts({"CRWD": [item("a", "CRWD", title="CrowdStrike bids for Zscaler")]}, {"CRWD": "short"},
                             {"CRWD": {"pct": -8.92}})
        t = f["tickers"][0]
        self.assertEqual((t["ticker"], t["held"], t["move_today_pct"]), ("CRWD", "short", -8.92))
        self.assertEqual(t["headlines"][0]["title"], "CrowdStrike bids for Zscaler")


class BookTest(unittest.TestCase):
    def setUp(self):
        store.DASH.mkdir(parents=True, exist_ok=True)
        portfolios.DIR.mkdir(parents=True, exist_ok=True)
        for f in list(portfolios.DIR.glob("*.json")) + [portfolios.REGISTRY, news_watch.STATE]:
            f.unlink(missing_ok=True)
        portfolios._migrate(force_new=True)
        portfolios.set_cash({"cash": 10000})
        store._quotes.clear()
        for target, attr, value in ((store, "levels", {"atrPct": 2.0}), (checks, "prefs", {**checks.DEFAULT_PREFS, "autoReanalyze": True}),
                                    (trader_skills, "root", Path(HOME))):
            p = mock.patch.object(target, attr, return_value=value)
            p.start(); self.addCleanup(p.stop)
        with mock.patch.object(store, "quotes", lambda ts: {t: {"price": 100.0, "previous": None} for t in ts}):
            for t in ("CRWD", "NOW", "TSN", "JD"):
                portfolios.record_trade({"ticker": t, "side": "sell", "quantity": 1, "price": 100.0, "stop": 105.0, "target": 90.0})
        self.edit_all(opened=NOW - 86400)

    def edit_all(self, **fields):
        data = portfolios.book()
        for p in data["positions"]:
            p.update(fields)
        portfolios._save(data)

    def edit(self, ticker, **fields):
        data = portfolios.book()
        next(p for p in data["positions"] if p["ticker"] == ticker).update(fields)
        portfolios._save(data)

    def position(self, ticker):
        return next(p for p in portfolios.book()["positions"] if p["ticker"] == ticker)

    def triage(self, answers, *items):
        """Run one hourly look with Claude's answers, synchronously."""
        ask = mock.patch.object(claude_review, "ask", return_value=({"tickers": answers}, ["m"]))
        ready = mock.patch.object(claude_review, "ready", return_value={"ready": True})
        news = mock.patch.object(trader_skills, "news", return_value=news_data(*items))
        sync = mock.patch.object(news_watch.threading, "Thread", lambda target, args, daemon: mock.Mock(start=lambda: target(*args)))
        with ask as asked, ready, news, sync:
            out = news_watch.check(notify := mock.Mock(), now=NOW)
        return out, asked, notify

    def test_material_news_brings_the_review_to_today_and_noise_does_not(self):
        out, asked, notify = self.triage(
            [{"ticker": "CRWD", "material": True, "direction": "for", "reason": "CrowdStrike bid for Zscaler in stock"},
             {"ticker": "NOW", "material": False, "direction": "unclear", "reason": "a Salesforce price target"}],
            item("a", "CRWD", title="CrowdStrike bids for Zscaler"), item("b", "NOW"))
        self.assertEqual(out, {"did": "asked", "tickers": ["CRWD", "NOW"]})
        asked.assert_called_once()
        crwd = self.position("CRWD")
        self.assertEqual((crwd["review_by"], crwd["news"]["date"], crwd["news"]["headlines"]), (TODAY, TODAY, ["CrowdStrike bids for Zscaler"]))
        self.assertEqual(self.position("NOW")["review_by"], IN_THREE)
        self.assertNotIn("news", self.position("NOW"))
        notify.assert_called_once()
        self.assertIn("CRWD", notify.call_args.args[0])
        seen = store.read_json(news_watch.STATE, {})
        self.assertEqual((sorted(seen["seen"]), seen["at"]), (["a", "b"], NOW))

    def test_it_looks_once_an_hour(self):
        self.triage([], item("a", "CRWD"))
        out, asked, _ = self.triage([], item("c", "CRWD"))
        self.assertEqual(out, {"did": "wait"})
        asked.assert_not_called()

    def test_seen_headlines_are_not_asked_about_again(self):
        self.triage([], item("a", "CRWD"))
        store.write_json(news_watch.STATE, {**store.read_json(news_watch.STATE, {}), "at": 0})
        out, asked, _ = self.triage([], item("a", "CRWD"))
        self.assertEqual(out, {"did": "no new headlines"})
        asked.assert_not_called()

    def test_a_failed_call_leaves_the_headlines_unseen_for_the_next_minute(self):
        with mock.patch.object(claude_review, "ask", side_effect=RuntimeError("down")), \
                mock.patch.object(claude_review, "ready", return_value={"ready": True}), \
                mock.patch.object(trader_skills, "news", return_value=news_data(item("a", "CRWD"))), \
                mock.patch.object(news_watch.threading, "Thread", lambda target, args, daemon: mock.Mock(start=lambda: target(*args))):
            news_watch.check(mock.Mock(), now=NOW)
        self.assertEqual(store.read_json(news_watch.STATE, {}), {})
        out, asked, _ = self.triage([{"ticker": "CRWD", "material": True, "direction": "against", "reason": "r"}], item("a", "CRWD"))
        self.assertEqual(self.position("CRWD")["review_by"], TODAY)

    def test_news_still_being_fetched_waits_for_the_next_minute(self):
        with mock.patch.object(trader_skills, "news", return_value={"status": "running", "data": None, "error": "", "at": 0}):
            self.assertEqual(news_watch.check(mock.Mock(), now=NOW), {"did": "fetching"})
        self.assertEqual(store.read_json(news_watch.STATE, {}), {})

    def test_nothing_happens_while_the_desk_does_not_re_run_the_agents(self):
        with mock.patch.object(checks, "prefs", return_value={**checks.DEFAULT_PREFS, "autoReanalyze": False}):
            self.assertEqual(news_watch.check(mock.Mock(), now=NOW), {"did": "wait"})

    def test_a_position_due_reviewed_or_opened_after_the_news_is_left_alone(self):
        self.edit("CRWD", review_by=TODAY)
        self.edit("NOW", review_date=TODAY)
        self.edit("TSN", opened=NOW)  # opened after a headline from half an hour ago
        answers = [{"ticker": t, "material": True, "direction": "against", "reason": "r"} for t in ("CRWD", "NOW", "TSN", "JD")]
        out, asked, notify = self.triage(answers, *(item(t, t) for t in ("CRWD", "NOW", "TSN", "JD")))
        self.assertEqual(out["tickers"], ["JD", "TSN"])  # CRWD and NOW cannot be brought forward, so are not asked about
        self.assertEqual([self.position(t)["review_by"] for t in ("NOW", "TSN", "JD")], [IN_THREE, IN_THREE, TODAY])
        self.assertEqual(notify.call_count, 1)

    def test_at_most_three_a_book_an_hour_the_news_against_first(self):
        directions = {"CRWD": "for", "NOW": "against", "TSN": "unclear", "JD": "against"}
        answers = [{"ticker": t, "material": True, "direction": d, "reason": "r"} for t, d in directions.items()]
        self.triage(answers, *(item(t, t) for t in directions))
        self.assertEqual({t: self.position(t)["review_by"] == TODAY for t in directions},
                         {"CRWD": False, "NOW": True, "TSN": True, "JD": True})

    def test_claude_is_told_at_the_review_that_news_brought_it_forward(self):
        self.edit("CRWD", news={"date": TODAY, "direction": "for", "reason": "bid for Zscaler", "headlines": ["h1"]})
        with mock.patch.object(store, "read_report", return_value={}), mock.patch.object(lessons, "brief", return_value={}):
            f = position_review.facts(portfolios.book(), self.position("CRWD"), {"decision": "SELL"}, 100.0, 10000.0)
            self.assertEqual(f["reviewed_on_news"], {"headlines": ["h1"], "direction": "for", "why": "bid for Zscaler"})
            self.edit("CRWD", news={"date": "2026-01-01"})
            f = position_review.facts(portfolios.book(), self.position("CRWD"), {"decision": "SELL"}, 100.0, 10000.0)
            self.assertNotIn("reviewed_on_news", f)
        self.assertIn("reviewed_on_news", position_review.SYSTEM)


if __name__ == "__main__":
    unittest.main()
