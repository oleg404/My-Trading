"""Offline tests for the outside regime score (tradingagents/dashboard/regime_score.py): the desk reads the report
the crypto-regime-analyzer skill's daily job leaves in the desk's home and shows it beside its own coin regime.
The score is shown, never traded on. No model, no network.

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../tests/test_regime_score.py -v
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HOME = tempfile.mkdtemp(prefix="desk-regime-score-")
os.environ["TRADINGAGENTS_HOME"] = HOME
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tradingagents" / "dashboard"))

import lessons  # noqa: E402
import regime_score  # noqa: E402
import risk  # noqa: E402

REAL_PATH = regime_score.PATH  # the read tests point it at a temp file
AS_OF = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
NOW = AS_OF.timestamp() + 2 * 3600


def part(score, signal, available=True):
    return {"score": score, "signal": signal, "data_available": available}


def report(score=37.4, zone="RISK_OFF", as_of=AS_OF.isoformat()):
    return {"metadata": {"as_of": as_of, "universe_size": 20},
            "components": {"btc_trend": part(45, "PRICE BELOW; 200DMA falling"), "alt_breadth": part(10, "5% of 19 alts above 200DMA"),
                           "dominance": part(50, "NO DATA: Need >= 31 daily dominance points", False),
                           "funding": part(75, "NEUTRAL (funding near baseline)"), "drawdown_vol": part(25, "Drawdown 38.5% from 1y high"),
                           "momentum_thrust": part(35, "WASHOUT: 0% of 20 coins positive over 30d")},
            "composite": {"score": score, "zone": zone, "guidance": "Defensive market conditions observed",
                          "components_available": 5, "components_total": 6}}


class SummaryTest(unittest.TestCase):
    def test_the_score_its_zone_and_its_age(self):
        s = regime_score.summary(report(), NOW)
        self.assertEqual((s["score"], s["zone"], s["label"]), (37.4, "RISK_OFF", "risk off"))
        self.assertEqual(s["asOf"], AS_OF.timestamp())
        self.assertFalse(s["stale"])
        self.assertEqual((s["available"], s["total"]), (5, 6))

    def test_six_parts_in_the_score_s_own_order_with_plain_names(self):
        parts = regime_score.summary(report(), NOW)["parts"]
        self.assertEqual([p["name"] for p in parts], ["BTC trend", "Alt breadth", "BTC dominance", "Funding",
                                                      "Drawdown and volatility", "30-day momentum"])
        self.assertEqual((parts[0]["score"], parts[0]["signal"]), (45, "PRICE BELOW; 200DMA falling"))

    def test_a_part_with_no_data_carries_no_score(self):
        dominance = regime_score.summary(report(), NOW)["parts"][2]
        self.assertIsNone(dominance["score"])  # the report's 50 is a placeholder the score never counted
        self.assertIn("NO DATA", dominance["signal"])

    def test_each_zone_has_its_words(self):
        for zone, label in (("RISK_ON", "risk on"), ("NEUTRAL", "neutral"), ("RISK_OFF", "risk off"), ("UNKNOWN", "not enough data")):
            self.assertEqual(regime_score.summary(report(zone=zone), NOW)["label"], label)

    def test_a_report_older_than_a_day_and_a_half_is_stale(self):
        self.assertFalse(regime_score.summary(report(), AS_OF.timestamp() + 35 * 3600)["stale"])
        self.assertTrue(regime_score.summary(report(), AS_OF.timestamp() + 37 * 3600)["stale"])

    def test_a_report_with_too_few_parts_has_no_score(self):
        s = regime_score.summary(report(score=None, zone="UNKNOWN"), NOW)
        self.assertIsNone(s["score"])
        self.assertEqual(s["label"], "not enough data")

    def test_a_report_it_cannot_read_is_no_score(self):
        for doc in (None, [], {}, {"composite": {"score": 37.4}}, report(as_of="yesterday"), report(score="high"),
                    report() | {"components": "none"}):
            self.assertIsNone(regime_score.summary(doc, NOW), doc)


class ReadTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp(prefix="regime-report-")) / "crypto_regime.json"
        patch = mock.patch.object(regime_score, "PATH", self.path)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_report_lives_in_the_desk_s_home(self):
        self.assertEqual(REAL_PATH, Path(HOME) / "crypto-regime" / "reports" / "crypto_regime.json")

    def test_no_report_is_no_score(self):
        self.assertIsNone(regime_score.read(NOW))

    def test_a_broken_file_is_no_score(self):
        self.path.write_text("{not json")
        self.assertIsNone(regime_score.read(NOW))

    def test_reads_the_report_the_job_left(self):
        self.path.write_text(json.dumps(report()))
        self.assertEqual(regime_score.read(NOW)["score"], 37.4)

    def test_the_record_tab_gets_it_on_coins_only(self):
        self.path.write_text(json.dumps(report()))
        quiet = {"side": None, "strength": None, "why": "no clear regime"}
        with mock.patch.object(risk, "regime", return_value=quiet), mock.patch.object(risk, "stalled", return_value={}), \
                mock.patch.object(risk, "snapback", return_value={}):
            markets = {m["market"]: m for m in lessons.report()["markets"]}
        self.assertEqual(markets["crypto"]["outsideScore"]["zone"], "RISK_OFF")
        self.assertIsNone(markets["stocks"]["outsideScore"])


if __name__ == "__main__":
    unittest.main()
