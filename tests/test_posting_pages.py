"""Offline tests for "Score a posting" on careers pages that don't publish the standard (schema.org)
job details: the agent follows the page's Apply link to a job system it reads from the feed, or reads
the job data a Phenom careers site builds into the page (no network, no API).

Run:  .venv/bin/python -m unittest discover tests
"""
import json
import unittest
from unittest import mock

import yaml
from pathlib import Path

from agent import manual
from agent.fetchers import Posting

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = dict(yaml.safe_load((ROOT / "settings.example.yaml").read_text(encoding="utf-8")),
                companies=[{"name": "Snowcap", "board": "ashby", "board_id": "snowcap"}])
ASHBY = "https://jobs.ashbyhq.com/snowcap/b857b13c-238c-4f98-811b-c879113061b8"
PAGE_URL = "https://careers.snowcap.com/us/en/job/SNCOUS19DA3E66/${title}"
DESC = "<p>" + "Lead programs across model training and inference infrastructure. " * 30 + "</p>"


def phenom_page(apply_url=ASHBY, extra_links=""):
    job = {"title": "Staff Technical Program Manager - AI/ML", "description": DESC, "applyUrl": apply_url,
           "reqId": "REQ21761", "postedDate": "2026-12-07T00:00:00.000+0000", "companyName": "Snowcap",
           "multi_location": [{"city": "Menlo Park", "cityStateCountry": "Menlo Park, California, United States"},
                              "Bellevue, Washington, United States"], "maxBase": 278300, "period": "year"}
    ddo = {"jobDetail": {"status": 200, "hits": 1, "data": {"job": job}}}
    return (f"<html><head><title>Job</title></head><body>{extra_links}"
            f"<script>phApp.ddo = {json.dumps(ddo)};</script></body></html>")


def ashby_posting():
    return Posting(company="Snowcap", source_id="b857b13c-238c-4f98-811b-c879113061b8",
                   title="Staff Technical Program Manager - AI/ML", locations=["US-CA-Menlo Park"], url=ASHBY,
                   description="From the Ashby feed. " * 100, posted="2026-12-07")


class FollowTheApplyLink(unittest.TestCase):
    def read(self, page, ashby=None):
        with mock.patch("agent.site_readers._request", lambda *a, **k: page), \
             mock.patch.object(manual, "_read_ashby", ashby or (lambda s, b, j: ashby_posting())) as _:
            return manual.read_link(PAGE_URL, SETTINGS)

    def test_a_phenom_page_is_read_from_the_job_board_its_apply_link_names(self):
        p = self.read(phenom_page())
        self.assertEqual((p.url, p.uid), (ASHBY, "Snowcap|b857b13c-238c-4f98-811b-c879113061b8"))

    def test_a_plain_page_with_one_posting_link_follows_it(self):
        page = '<html><body><a href="https://job-boards.greenhouse.io/snowcap/jobs/12345?gh_src=x">Apply</a></body></html>'
        with mock.patch("agent.site_readers._request", lambda *a, **k: page), \
             mock.patch.object(manual, "_read_greenhouse", lambda s, b, j: ashby_posting()) as gh:
            manual.read_link(PAGE_URL, SETTINGS)

    def test_a_page_linking_to_several_postings_is_not_guessed(self):
        page = ('<a href="https://jobs.lever.co/snowcap/11111111-1111-1111-1111-111111111111">A</a>'
                '<a href="https://jobs.lever.co/snowcap/22222222-2222-2222-2222-222222222222">B</a>')
        with mock.patch("agent.site_readers._request", lambda *a, **k: page):
            with self.assertRaises(manual.NeedsPaste):
                manual.read_link(PAGE_URL, SETTINGS)

    def test_if_the_job_board_no_longer_has_it_the_page_data_is_used(self):
        def gone(*a):
            raise manual.NeedsPaste("closed")
        p = self.read(phenom_page(), ashby=gone)
        self.assertEqual((p.url, p.source_id), (PAGE_URL, "REQ21761"))


class PhenomPageData(unittest.TestCase):
    def test_the_built_in_job_data_is_read(self):
        with mock.patch("agent.site_readers._request", lambda *a, **k: phenom_page(apply_url="")):
            p = manual.read_link(PAGE_URL, SETTINGS)
        self.assertEqual((p.title, p.company, p.posted, p.pay_top, p.locations),
                         ("Staff Technical Program Manager - AI/ML", "Snowcap", "2026-12-07", 278300.0,
                          ["Menlo Park, California, United States", "Bellevue, Washington, United States"]))
        manual.check_reliable(p, pasted=False)

    def test_a_page_with_neither_still_asks_for_the_text(self):
        with mock.patch("agent.site_readers._request", lambda *a, **k: "<html><body>Hello</body></html>"):
            with self.assertRaises(manual.NeedsPaste):
                manual.read_link(PAGE_URL, SETTINGS)


class ClosedPostings(unittest.TestCase):
    def test_a_greenhouse_posting_that_answers_not_found_on_a_live_board_is_closed(self):
        from agent.fetchers import BoardNotFound

        def get(url, **k):
            if "/jobs/" in url:
                raise BoardNotFound("Board not found")
            return {"name": "Snowcap"}
        with mock.patch("agent.fetchers._get", get):
            with self.assertRaises(manual.NeedsPaste) as e:
                manual.read_link("https://job-boards.greenhouse.io/snowcap/jobs/123", SETTINGS)
        self.assertIn("isn't on Snowcap's job board any more", str(e.exception))

    def test_a_greenhouse_board_that_is_gone_says_so(self):
        from agent.fetchers import BoardNotFound

        def get(url, **k):
            raise BoardNotFound("Board not found")
        with mock.patch("agent.fetchers._get", get):
            with self.assertRaises(manual.NeedsPaste) as e:
                manual.read_link("https://job-boards.greenhouse.io/snowcap/jobs/123", SETTINGS)
        self.assertIn("job board wasn't found", str(e.exception))

    def test_a_workday_posting_that_answers_403_on_a_live_board_is_closed(self):
        import requests

        def req(method, url, **k):
            if method == "GET":
                r = requests.Response()
                r.status_code = 403
                raise requests.HTTPError("403", response=r)
            return {"total": 5, "jobPostings": []}
        with mock.patch("agent.site_readers._request", req):
            with self.assertRaises(manual.NeedsPaste) as e:
                manual.read_link("https://acme.wd5.myworkdayjobs.com/External/job/San-Jose/TPM_R1", SETTINGS)
        self.assertIn("may have closed", str(e.exception))

    def test_greenhouse_jobs_on_a_front_end_site_are_matched_by_the_path(self):
        settings = dict(SETTINGS, companies=[{"name": "Lyft", "board": "greenhouse", "board_id": "lyft"}])
        with mock.patch.object(manual, "_read_greenhouse", lambda s, b, j: (b, j)):
            got = manual.read_link("https://app.careerpuck.com/job-board/lyft/job/89?gh_jid=89", settings)
        self.assertEqual(got, ("lyft", "89"))


if __name__ == "__main__":
    unittest.main()
