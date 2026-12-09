"""Offline tests: when a careers page can't be read (it refuses automated readers) or doesn't say
which job system it uses, "Search a careers page" checks the daily search, looks the company up by
name on Greenhouse, Lever and Ashby, and otherwise asks for the link an Apply button opens, which it
remembers for that page (no network, no API).

Run:  .venv/bin/python -m unittest discover tests
"""
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests
import yaml

from agent import careers_search as cs, db
from agent.fetchers import Posting

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = yaml.safe_load((ROOT / "settings.example.yaml").read_text(encoding="utf-8"))
BLOCKED = "https://search-careers.motorco.com/en/"
WORKDAY = "https://motorco.wd5.myworkdayjobs.com/en-US/Careers_MC/job/San-Jose/Staff-TPM_JR-1"


def refuse(*a, **k):
    r = requests.Response()
    r.status_code = 403
    raise requests.HTTPError("403 Forbidden", response=r)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(cs, "KNOWN_SITES_FILE", self.tmp / "known.json"),
                        mock.patch.object(cs, "SEARCH_DIR", self.tmp / "searches"),
                        mock.patch.object(db, "DB_FILE", self.tmp / "jobs.db"), mock.patch.object(db, "DATA_DIR", self.tmp)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def resolve(self, url=BLOCKED, settings=None, company="", feeds=(), page=refuse):
        tried = []

        def has_feed(board, board_id):
            tried.append((board, board_id))
            return (board, board_id) in feeds
        with mock.patch("agent.site_readers._request", page), mock.patch.object(cs, "_has_feed", has_feed):
            return cs.resolve(url, settings or dict(EXAMPLE, companies=[]), company), tried


class Names(Base):
    def test_candidates_come_from_the_name_and_the_address(self):
        self.assertEqual(cs.name_candidates("https://search-careers.gm.com/en/"), ["gm"])
        self.assertEqual(cs.name_candidates("https://search-careers.gm.com/en/", "General Motors"), ["generalmotors", "gm"])
        self.assertEqual(cs.name_candidates("https://careers.withwaymo.com/"), ["withwaymo", "waymo"])


class AddressNames(Base):
    SETTINGS = dict(EXAMPLE, companies=[{"name": n, "board": "greenhouse", "board_id": n.lower()}
                                        for n in ("Pinterest", "Roku", "Lyft", "Waymo")])

    def test_careers_words_are_trimmed_from_the_address(self):
        self.assertEqual(cs.name_candidates("https://www.pinterestcareers.com/"), ["pinterestcareers", "pinterest"])
        self.assertEqual(cs.name_candidates("https://www.lifeatspotify.com/jobs"), ["lifeatspotify", "spotify"])
        self.assertEqual(cs.name_candidates("https://www.workato.com/careers"), ["workato"])   # never "ato"

    def test_the_daily_search_company_named_in_the_address_or_path(self):
        for url, name in [("https://www.pinterestcareers.com/", "Pinterest"), ("https://www.weareroku.com/", "Roku"),
                          ("https://app.careerpuck.com/job-board/lyft", "Lyft"), ("https://careers.withwaymo.com/", "Waymo")]:
            self.assertEqual(cs.address_match(self.SETTINGS, url)["name"], name, url)
        self.assertIsNone(cs.address_match(self.SETTINGS, "https://search-careers.gm.com/en/"))

    def test_a_blocked_page_named_after_a_daily_search_company_uses_its_entry(self):
        src, tried = self.resolve("https://www.pinterestcareers.com/", settings=self.SETTINGS)
        self.assertEqual((src["entry"]["name"], src["in_settings"], tried), ("Pinterest", True, []))


class BlockedPage(Base):
    def test_a_company_already_in_the_daily_search_uses_its_entry(self):
        settings = dict(EXAMPLE, companies=[{"name": "Motor Co", "board": "workday", "host": "motorco.wd5.myworkdayjobs.com",
                                             "tenant": "motorco", "site": "Careers_MC"}])
        src, tried = self.resolve(settings=settings, company="Motor Co")
        self.assertEqual((src["board"], src["in_settings"], tried), ("workday", True, []))

    def test_found_by_name_on_a_public_feed(self):
        src, tried = self.resolve(company="Motor Co", feeds={("lever", "motorco")})
        self.assertEqual((src["board"], src["entry"]["board_id"], src["entry"]["name"], src["how"]),
                         ("lever", "motorco", "Motor Co", "by name"))
        self.assertLessEqual(len(tried), 9)

    def test_otherwise_it_asks_for_the_apply_link(self):
        with self.assertRaises(cs.NeedsLink) as e:
            self.resolve()
        self.assertIn("refuses automated readers", str(e.exception))
        self.assertIn("click Apply", str(e.exception))

    def test_a_readable_page_with_no_job_system_is_looked_up_before_reading_links(self):
        page = lambda *a, **k: "<html><head><title>Motor Co</title></head><body>Jobs</body></html>"
        src, _ = self.resolve(page=page, feeds={("ashby", "motorco")})
        self.assertEqual((src["board"], src["entry"]["board_id"]), ("ashby", "motorco"))


class Remembering(Base):
    def run_search(self, url, postings=(), **params):
        state = cs.new_state(dict({"url": url, "staff": True, "senior": True, "period": "10"}, **params))
        with mock.patch("agent.site_readers._request", refuse), mock.patch.object(cs, "_has_feed", lambda *a: False), \
             mock.patch.object(cs, "read", lambda *a, **k: (list(postings), [])):
            return cs.run(state, dict(EXAMPLE, companies=[]))

    def test_the_page_shows_the_apply_link_box(self):
        state = self.run_search(BLOCKED)
        self.assertEqual((state["status"], state.get("need_link")), ("failed", True))
        import app as webapp
        with mock.patch.object(webapp.careers_search, "load", lambda sid: state):
            html = webapp.app.test_client().get(f"/careers-search/{state['id']}").get_data(as_text=True)
        self.assertIn("Paste the Apply link", html)
        self.assertIn(f'name="for_page" value="{BLOCKED}"', html)

    def test_an_apply_link_that_works_is_remembered_for_the_page(self):
        p = Posting(company="Motorco", source_id="1", title="Staff Technical Program Manager", locations=["San Jose, CA"],
                    url=WORKDAY, description="", posted=dt.date.today().isoformat())
        state = self.run_search(WORKDAY, [p], for_page=BLOCKED, company="Motor Co", pick=True)
        self.assertEqual(state["status"], "needs_confirm")
        self.assertEqual(cs.known_site(BLOCKED)["host"], "motorco.wd5.myworkdayjobs.com")
        # next time, the blocked page goes straight to that board, without asking the page
        src, tried = self.resolve(page=lambda *a, **k: self.fail("the page was asked"))
        self.assertEqual((src["board"], src["entry"]["site"], src["entry"]["name"], src["how"], tried),
                         ("workday", "Careers_MC", "Motor Co", "remembered", []))

    def test_an_apply_link_that_finds_nothing_is_not_remembered(self):
        self.run_search(WORKDAY, [], for_page=BLOCKED)
        self.assertIsNone(cs.known_site(BLOCKED))


if __name__ == "__main__":
    unittest.main()
