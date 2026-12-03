"""Offline tests: a job board that answers 404 (moved or closed) is retried once, reported as
"Board not found", not retried in later runs (until a weekly check or a settings change), and the
careers-page reader used for companies with no public feed (no network, no API).

Run:  .venv/bin/python -m unittest discover tests
"""
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from agent import fetchers, site_readers as sr

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = yaml.safe_load((ROOT / "settings.example.yaml").read_text(encoding="utf-8"))


class Answer:
    def __init__(self, status, data=None):
        self.status_code, self._data = status, data or {}

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"{self.status_code} error")


class FeedNotFound(unittest.TestCase):
    def read(self, answers):
        calls, sleeps = [], []
        with mock.patch.object(fetchers, "robots_check", lambda url: None), \
             mock.patch.object(fetchers.time, "sleep", sleeps.append), \
             mock.patch.object(fetchers.http, "fetch", lambda *a, **k: calls.append(a) or answers.pop(0)):
            try:
                return fetchers._get("https://boards-api.greenhouse.io/v1/boards/gone/jobs"), calls, sleeps
            except fetchers.BoardNotFound as e:
                return e, calls, sleeps

    def test_404_is_retried_once_then_reported_as_board_not_found(self):
        result, calls, sleeps = self.read([Answer(404), Answer(404), Answer(200)])
        self.assertIsInstance(result, fetchers.BoardNotFound)
        self.assertIn("Board not found — the company may have moved its job board", str(result))
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [fetchers.WAIT_404])

    def test_a_404_that_clears_on_the_retry_is_read(self):
        result, calls, _ = self.read([Answer(404), Answer(200, {"jobs": []})])
        self.assertEqual(result, {"jobs": []})
        self.assertEqual(len(calls), 2)

    def test_a_good_board_is_asked_once(self):
        result, calls, sleeps = self.read([Answer(200, {"jobs": [1]})])
        self.assertEqual((result, len(calls), sleeps), ({"jobs": [1]}, 1, []))


class LaterRuns(unittest.TestCase):
    def setUp(self):
        import run_daily
        from agent import db
        self.run_daily, self.db = run_daily, db
        self.tmp = Path(tempfile.mkdtemp())
        self.read = []
        self.gone = {"Gone"}

    def fetch(self, c, **k):
        self.read.append(c["name"])
        if c["name"] in self.gone:
            raise fetchers.BoardNotFound(f"{fetchers.BOARD_NOT_FOUND} (https://example.com/{c['board_id']})")
        return []

    def run_once(self, companies):
        self.read = []
        rd, db = self.run_daily, self.db
        with mock.patch.object(db, "DB_FILE", self.tmp / "jobs.db"), mock.patch.object(db, "DATA_DIR", self.tmp), \
             mock.patch.object(rd, "DATA_DIR", self.tmp), mock.patch.object(rd, "LOG_DIR", self.tmp), \
             mock.patch.object(rd, "load_settings", lambda: dict(EXAMPLE, companies=companies)), \
             mock.patch.object(rd, "resume_text", lambda p: "resume"), \
             mock.patch.object(rd, "score_posting", side_effect=AssertionError("API called")), \
             mock.patch.object(rd, "fetch_company", self.fetch):
            rd.run(trigger="test")
            with db.connect() as c:
                kinds = {r["company"]: r["kind"] for r in c.execute(
                    "SELECT * FROM run_failures WHERE run_id=(SELECT MAX(id) FROM runs)")}
            return self.read, kinds, db.missing_board("Gone")

    def test_not_retried_in_later_runs_until_its_entry_changes(self):
        companies = [{"name": "Gone", "board": "greenhouse", "board_id": "old"}, {"name": "Fine", "board": "x"}]
        read, kinds, gone = self.run_once(companies)
        self.assertEqual(sorted(read), ["Fine", "Gone"])
        self.assertEqual(kinds, {"Gone": "not_found"})
        self.assertEqual(gone["board"], "greenhouse:old")

        read, kinds, _ = self.run_once(companies)                  # next run: not asked again, still reported
        self.assertEqual(read, ["Fine"])
        self.assertEqual(kinds, {"Gone": "not_found"})

        self.gone = set()                                     # the entry is fixed in settings.yaml
        companies[0] = {"name": "Gone", "board": "ashby", "board_id": "new"}
        read, kinds, gone = self.run_once(companies)
        self.assertEqual(sorted(read), ["Fine", "Gone"])
        self.assertEqual(kinds, {})
        self.assertIsNone(gone)                               # cleared once it reads

    def test_checked_again_after_a_week(self):
        companies = [{"name": "Gone", "board": "greenhouse", "board_id": "old"}]
        self.run_once(companies)
        week_ago = (dt.date.today() - dt.timedelta(days=8)).isoformat()
        with mock.patch.object(self.db, "DB_FILE", self.tmp / "jobs.db"), mock.patch.object(self.db, "DATA_DIR", self.tmp):
            with self.db.connect() as c:
                c.execute("UPDATE missing_boards SET since=?, last_checked=?", (week_ago, week_ago))
        read, kinds, gone = self.run_once(companies)
        self.assertEqual(read, ["Gone"])
        self.assertEqual(gone["since"], week_ago)             # first-missing date is kept
        self.assertEqual(gone["last_checked"], dt.date.today().isoformat())


class RetryButton(unittest.TestCase):
    def test_retry_failed_skips_boards_not_found(self):
        import app as webapp
        rows = [{"company": "Gone", "retried_by": None, "kind": "not_found"},
                {"company": "Flaky", "retried_by": None, "kind": "failed"},
                {"company": "Half", "retried_by": None, "kind": "partial"}]
        with mock.patch.object(webapp, "code_is_stale", lambda: False), \
             mock.patch.object(webapp.db, "failures_for", lambda ids: {7: rows}), \
             mock.patch.object(webapp, "_run_lock_held", lambda: False), \
             mock.patch.dict(webapp.RUN_STATE, {"running": False}), \
             mock.patch.object(webapp.threading, "Thread") as thread:
            webapp.app.test_client().post("/retry-failed", data={"run_id": "7", "csrf": webapp.CSRF_TOKEN},
                                          environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(thread.call_args.kwargs["kwargs"]["only"], ["Flaky"])


class CareersPage(unittest.TestCase):
    CO = {"name": "Cursor", "board": "careers_page", "url": "https://cursor.com/careers", "pause": 0}

    def read(self, page):
        with mock.patch.object(sr, "_request", lambda *a, **k: page):
            return sr.run_reader(self.CO)

    def test_no_open_positions(self):
        found = self.read(r'self.__next_f.push([1,"{\"jobs\":[],\"introParagraphs\":[\"Cursor is\"]}"])')
        self.assertEqual((list(found), found.error), ([], ""))

    def test_jobs_are_read(self):
        page = (r'{\"jobs\":[{\"title\":\"Staff Technical Program Manager\",\"slug\":\"staff-tpm\",'
                r'\"location\":{\"name\":\"San Francisco\"},\"description\":\"Lead programs. $250,000 - $300,000\"}]}')
        found = self.read(page)
        self.assertEqual(found.error, "")
        p = found[0]
        self.assertEqual((p.title, p.locations, p.url, p.pay_top),
                         ("Staff Technical Program Manager", ["San Francisco"],
                          "https://cursor.com/careers/staff-tpm", 300000.0))

    def test_an_unknown_format_is_reported_not_guessed(self):
        self.assertIn("format this reader doesn't know", self.read(r'{\"jobs\":[{\"x\":1}]}').error)

    def test_a_page_without_a_job_list_is_reported(self):
        self.assertIn("no job list found", self.read("<html>Careers</html>").error)


if __name__ == "__main__":
    unittest.main()
