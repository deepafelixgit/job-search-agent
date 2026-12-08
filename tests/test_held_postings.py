"""Offline tests for the safety net: a company already checked before that suddenly has more than
max_new_per_company new postings in one run has them held for review instead of scored; the web
app lets the user score the checked ones and skips the rest (no network, no API).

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
TODAY = dt.date.today().isoformat()


def postings(company, n, start=0):
    return [Posting(company=company, source_id=f"{company}{i}", title="Staff Technical Program Manager",
                    locations=["San Jose, CA"], url=f"https://example.com/{company}/{i}", description="",
                    posted=TODAY) for i in range(start, start + n)]


class Base(unittest.TestCase):
    def setUp(self):
        import run_daily
        from agent import db
        self.rd, self.db = run_daily, db
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(db, "DB_FILE", self.tmp / "jobs.db"),
                        mock.patch.object(db, "DATA_DIR", self.tmp)]
        for p in self.patches:
            p.start()
        self.scored = []

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def fake_score(self, model, resume, p):
        self.scored.append(p.uid)
        return {"score": 7, "reason": "ok"}

    def run_once(self, found, **settings):
        rd = self.rd
        companies = [{"name": c, "board": "greenhouse"} for c in sorted({p.company for p in found} or {"Acme"})]
        with mock.patch.object(rd, "DATA_DIR", self.tmp), mock.patch.object(rd, "LOG_DIR", self.tmp), \
             mock.patch.object(rd, "load_settings", lambda: dict(EXAMPLE, companies=companies, **settings)), \
             mock.patch.object(rd, "resume_text", lambda p: "resume"), \
             mock.patch.object(rd, "score_posting", self.fake_score), \
             mock.patch.object(rd, "fetch_company", lambda c, **k: [p for p in found if p.company == c["name"]]):
            return rd.run(trigger="test")


class DailyRun(Base):
    def test_a_sudden_flood_is_held_not_scored(self):
        self.run_once(postings("Acme", 1) + postings("Beta", 1))          # first check of both
        self.scored = []
        result = self.run_once(postings("Acme", 20, start=1) + postings("Beta", 3, start=1))
        self.assertEqual(len(self.scored), 3)                              # only Beta's
        self.assertTrue(all(u.startswith("Beta") for u in self.scored))
        self.assertEqual(self.db.held_summary(), [{"company": "Acme", "n": 20, "held_on": TODAY}])
        self.assertIn("Held for review", result["message"])

    def test_held_postings_are_not_held_again_or_scored_on_the_next_run(self):
        self.run_once(postings("Acme", 1))
        self.run_once(postings("Acme", 20, start=1))
        self.scored = []
        self.run_once(postings("Acme", 20, start=1))
        self.assertEqual(self.scored, [])
        self.assertEqual(self.db.held_summary()[0]["n"], 20)

    def test_up_to_the_limit_is_scored_as_usual(self):
        self.run_once(postings("Acme", 1))
        self.scored = []
        self.run_once(postings("Acme", 15, start=1))
        self.assertEqual(len(self.scored), 15)
        self.assertEqual(self.db.held_summary(), [])

    def test_a_first_check_is_not_held(self):
        self.run_once(postings("Acme", 30))
        self.assertEqual(len(self.scored), 30)

    def test_zero_turns_it_off(self):
        self.run_once(postings("Acme", 1))
        self.scored = []
        self.run_once(postings("Acme", 30, start=1), max_new_per_company=0)
        self.assertEqual(len(self.scored), 30)


class Review(Base):
    def hold_twenty(self):
        self.run_once(postings("Acme", 1))
        self.run_once(postings("Acme", 20, start=1))
        return [p.uid for p, _, _ in self.db.held_postings("Acme")]

    def decide(self, chosen):
        from agent import held
        with mock.patch("agent.scorer.score_posting", self.fake_score), \
             mock.patch("agent.resume.resume_text", lambda p: "resume"), \
             mock.patch("agent.config.resume_path", lambda s: "resume.pdf"):
            return held.decide("Acme", chosen, settings=EXAMPLE)

    def test_checked_ones_are_scored_onto_todays_list_and_the_rest_skipped(self):
        uids = self.hold_twenty()
        self.scored = []
        state = self.decide(uids[:3])
        self.assertEqual(sorted(self.scored), sorted(uids[:3]))
        self.assertEqual((state["scored"], state["skipped"]), (3, 17))
        self.assertEqual(self.db.held_summary(), [])
        self.assertEqual({r["run_date"] for r in self.db.get_postings(uids[:3])}, {TODAY})
        self.scored = []
        self.run_once(postings("Acme", 21))                                # skipped ones never come back
        self.assertEqual(self.scored, [])

    def test_skip_all(self):
        uids = self.hold_twenty()
        self.scored = []
        state = self.decide([])
        self.assertEqual((self.scored, state["skipped"]), ([], 20))
        self.assertEqual(self.db.get_postings(uids), [])

    def test_a_failed_score_stays_held(self):
        uids = self.hold_twenty()

        def boom(model, resume, p):
            raise RuntimeError("API down")
        from agent import held
        with mock.patch("agent.scorer.score_posting", boom), \
             mock.patch("agent.resume.resume_text", lambda p: "resume"), \
             mock.patch("agent.config.resume_path", lambda s: "resume.pdf"):
            state = held.decide("Acme", uids[:2], settings=EXAMPLE)
        self.assertEqual(state["failed"], 2)
        self.assertEqual(self.db.held_summary()[0]["n"], 2)


class Pages(Base):
    def test_day_page_notice_and_review_page(self):
        import app as webapp
        self.run_once(postings("Acme", 1))
        self.run_once(postings("Acme", 20, start=1))
        c = webapp.app.test_client()
        day = c.get(f"/day/{TODAY}").get_data(as_text=True)
        self.assertIn("Acme: 20 new postings held for your review", day)
        page = c.get("/held/Acme").get_data(as_text=True)
        self.assertEqual(page.count('name="pick_uid"'), 20)
        self.assertNotIn('checked aria-label', page)                       # nothing checked to start
        r = c.post("/held/Acme", data={"csrf": webapp.CSRF_TOKEN, "action": "score"})
        self.assertIn("Check+at+least+one", r.headers["Location"])


if __name__ == "__main__":
    unittest.main()
