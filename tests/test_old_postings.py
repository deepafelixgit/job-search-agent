"""Offline tests: on later runs, a posting not seen before is scored only if it was posted no more
than first_check_days before the company's last complete read. A reader that suddenly reaches
further back (as the Apple reader did after its searches changed) must not fill the day with
months-old postings (no network, no API).

Run:  .venv/bin/python -m unittest discover tests
"""
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from agent.fetchers import Posting

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = yaml.safe_load((ROOT / "settings.example.yaml").read_text(encoding="utf-8"))
TODAY = dt.date.today()


def ago(days):
    return None if days is None else (TODAY - dt.timedelta(days=days)).isoformat()


def posting(sid, days):
    city = "San Jose, CA"
    return Posting(company="Acme", source_id=sid, title="Staff Technical Program Manager",
                   locations=[city], url=f"https://example.com/{sid}", description="", posted=ago(days))


class OldPostingsOnLaterRuns(unittest.TestCase):
    def setUp(self):
        import run_daily
        from agent import db
        self.rd, self.db = run_daily, db
        self.tmp = Path(tempfile.mkdtemp())
        self.window = int(EXAMPLE.get("first_check_days") or 7)

    def run_once(self, found):
        scored = []
        rd, db = self.rd, self.db
        with mock.patch.object(db, "DB_FILE", self.tmp / "jobs.db"), mock.patch.object(db, "DATA_DIR", self.tmp), \
             mock.patch.object(rd, "DATA_DIR", self.tmp), mock.patch.object(rd, "LOG_DIR", self.tmp), \
             mock.patch.object(rd, "load_settings",
                               lambda: dict(EXAMPLE, companies=[{"name": "Acme", "board": "greenhouse"}])), \
             mock.patch.object(rd, "resume_text", lambda p: "resume"), \
             mock.patch.object(rd, "score_posting",
                               lambda m, r, p: scored.append(p.source_id) or {"score": 7, "reason": "ok"}), \
             mock.patch.object(rd, "fetch_company", lambda c, **k: list(found)):
            rd.run(trigger="test")
        return sorted(scored)

    def mark_read(self, days_ago):
        with mock.patch.object(self.db, "DB_FILE", self.tmp / "jobs.db"), mock.patch.object(self.db, "DATA_DIR", self.tmp):
            self.db.mark_company_checked("Acme", ago(days_ago))

    def test_first_check_scores_only_the_recent_window(self):
        found = [posting("new", 1), posting("old", self.window + 5)]
        self.assertEqual(self.run_once(found), ["new"])

    def test_later_run_skips_months_old_postings_a_reader_suddenly_returns(self):
        self.run_once([posting("first", 1)])
        found = [posting("first", 1), posting("yesterday", 1), posting("200 days", 200),
                 posting("undated", None)]
        self.assertEqual(self.run_once(found), ["undated", "yesterday"])

    def test_a_company_not_read_for_a_while_keeps_its_gap(self):
        # Last complete read 10 days ago: postings from just before then still count.
        self.run_once([posting("first", 30)])
        self.mark_read(10)
        just_before_last_read = 10 + self.window - 1
        found = [posting("gap", just_before_last_read), posting("too old", 10 + self.window + 1)]
        self.assertEqual(self.run_once(found), ["gap"])

    def test_last_read_moves_forward_but_first_check_date_stays(self):
        self.run_once([])
        self.mark_read(0)
        with mock.patch.object(self.db, "DB_FILE", self.tmp / "jobs.db"), mock.patch.object(self.db, "DATA_DIR", self.tmp):
            with self.db.connect() as c:
                row = c.execute("SELECT * FROM companies_checked").fetchone()
        self.assertEqual(row["first_checked"], TODAY.isoformat())
        self.assertEqual(row["last_read"], TODAY.isoformat())


if __name__ == "__main__":
    unittest.main()
