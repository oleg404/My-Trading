"""Offline tests for the agent-job time limit in the desk server (tradingagents/dashboard/server.py): a worker that
hangs is stopped, so the one-at-a-time queue moves on. No model, no network.

Run (from the tradingagents folder, so its package wins over the repo folder of the same name):
    cd tradingagents && .venv/bin/python ../tests/test_job_limit.py -v
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HOME = tempfile.mkdtemp(prefix="desk-jobs-")
os.environ["TRADINGAGENTS_HOME"] = HOME
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tradingagents" / "dashboard"))

import server  # noqa: E402


def worker(seconds: float) -> subprocess.Popen:
    """A stand-in worker in its own process group, as run_job starts the real one."""
    return subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})"], start_new_session=True)


class JobLimitTest(unittest.TestCase):
    def test_a_hung_worker_is_stopped_at_the_limit(self):
        proc = worker(60)
        t0 = time.monotonic()
        self.assertTrue(server.wait_job(proc, 0.5))
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIsNotNone(proc.poll())  # the process is gone, not left running

    def test_a_worker_that_finishes_in_time_is_not_touched(self):
        proc = worker(0)
        self.assertFalse(server.wait_job(proc, 30))
        self.assertEqual(proc.returncode, 0)

    def test_analyses_have_a_limit_and_backtests_run_as_long_as_they_need(self):
        self.assertEqual(server.JOB_LIMIT["analyze"], 30 * 60)
        self.assertIsNone(server.JOB_LIMIT.get("backtest"))
        proc = worker(0)
        self.assertFalse(server.wait_job(proc, None))

    def test_a_job_stopped_at_the_limit_is_failed_with_the_reason(self):
        job = {"id": "j" * 32, "kind": "analyze", "status": "running"}
        server.finish(job, -15, "Ai Message\n")
        server.timed_out(job)
        self.assertEqual(job["status"], "failed")
        self.assertIn("30 minutes", job["error"])
        cancelled = {"id": "c" * 32, "kind": "analyze", "status": "cancelled"}
        server.timed_out(cancelled)  # the user's cancel stays a cancel
        self.assertEqual(cancelled["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
