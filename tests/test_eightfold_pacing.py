"""Offline tests: Eightfold career sites are paced as strict sites (one request at a time, 2 seconds
apart), and the daily run reads Eightfold companies one after another, never at the same time,
while other boards are still read in parallel (no network, no API).

Run:  .venv/bin/python -m unittest discover tests
"""
import threading
import time
import unittest

from agent import http

EIGHTFOLD_HOSTS = ["apply.careers.microsoft.com", "careers.qualcomm.com", "explore.jobs.netflix.net",
                   "paypal.eightfold.ai", "netapp.eightfold.ai"]


class Pacing(unittest.TestCase):
    def test_every_eightfold_host_is_slow(self):
        for h in EIGHTFOLD_HOSTS:
            self.assertTrue(http._slow(h), h)

    def test_ordinary_hosts_are_not(self):
        self.assertFalse(http._slow("boards-api.greenhouse.io"))


class ReadOrder(unittest.TestCase):
    def test_eightfold_companies_never_overlap_and_results_keep_their_order(self):
        import run_daily
        companies = ([{"name": f"E{i}", "board": "eightfold"} for i in range(4)] +
                     [{"name": f"G{i}", "board": "greenhouse"} for i in range(4)])
        lock, running, overlap, greenhouse_together = threading.Lock(), set(), [], []

        def fetch(c):
            with lock:
                running.add(c["name"])
                if sum(n.startswith("E") for n in running) > 1:
                    overlap.append(set(running))
                greenhouse_together.append(sum(n.startswith("G") for n in running))
            time.sleep(0.05)
            with lock:
                running.discard(c["name"])
            return c["name"]

        results = run_daily.read_all(companies, fetch)
        self.assertEqual(results, [c["name"] for c in companies])
        self.assertEqual(overlap, [])
        self.assertGreater(max(greenhouse_together), 1)              # others still run in parallel


if __name__ == "__main__":
    unittest.main()
