"""Offline tests: "Search a careers page" accepts a company name. The name is looked up in settings.yaml,
then on the public feeds of Greenhouse, Ashby, Lever, SmartRecruiters and Workable, and only then with one
(mocked) web search; what's found waits for confirmation and is remembered (no network, no API).

Run:  .venv/bin/python -m unittest discover tests
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

from agent import careers_search as cs, company_lookup as cl, site_readers
from agent.robots import RobotsDisallowed

SETTINGS = {"models": {"scoring": "claude-sonnet-5-5"},
            "companies": [{"name": "Apple", "board": "apple"},
                          {"name": "Nvidia", "board": "workday", "host": "nvidia.wd5.myworkdayjobs.com",
                           "tenant": "nvidia", "site": "NVIDIAExternalCareerSite"}]}


def http_error(code):
    r = requests.Response()
    r.status_code = code
    return requests.HTTPError(f"{code}", response=r)


class FakeWeb:
    """Answers the readers' requests from a table {url: answer}; anything else is a 404. SmartRecruiters'
    API is refused by robots.txt, as it is for real."""

    def __init__(self, table):
        self.table, self.calls = table, []

    def __call__(self, method, url, params=None, json_body=None, html=False):
        self.calls.append(url)
        if "api.smartrecruiters.com" in url:
            raise RobotsDisallowed(url)
        if url in self.table:
            return self.table[url]
        raise http_error(404)


def no_search(name, settings):
    raise AssertionError("the web search must not run when an earlier step found the company")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(cl, "KNOWN_FILE", self.tmp / "known_companies.json"),
                        mock.patch.object(cs, "SEARCH_DIR", self.tmp / "searches"),
                        mock.patch.object(cs, "KNOWN_SITES_FILE", self.tmp / "known_sites.json")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def web(self, table):
        fake = FakeWeb(table)
        p = mock.patch.object(site_readers, "_request", fake)
        p.start()
        self.patches.append(p)
        return fake


GH_JOBS = {"jobs": [{"title": "Staff Technical Program Manager", "company_name": "Acme Robotics"},
                    {"title": "Software Engineer", "company_name": "Acme Robotics"},
                    {"title": "Recruiter", "company_name": "Acme Robotics"},
                    {"title": "Designer", "company_name": "Acme Robotics"}]}


class TestNameOrLink(unittest.TestCase):
    def test_links_and_names(self):
        for text in ("https://careers.withwaymo.com/", "jobs.lever.co/acme", "careers.example.com/jobs"):
            self.assertTrue(cl.is_link(text), text)
        for text in ("Waymo", "Scale AI", "Acme, Inc.", "AT&T"):
            self.assertFalse(cl.is_link(text), text)
        self.assertEqual(cl.as_link("jobs.lever.co/acme"), "https://jobs.lever.co/acme")

    def test_board_names_two_at_most(self):
        self.assertEqual(cl.board_names("Mistral AI"), ["mistralai", "mistral"])
        self.assertEqual(cl.board_names("Agility Robotics"), ["agilityrobotics", "agility-robotics"])
        self.assertEqual(cl.board_names("Waymo LLC"), ["waymo"])


class TestLookup(Base):
    def test_name_in_settings(self):
        web = self.web({})
        res = cl.lookup("apple", SETTINGS, no_search)
        self.assertEqual(res["step"], "a")
        c = res["candidates"][0]
        self.assertEqual((c["name"], c["board"]), ("Apple", "apple"))
        self.assertIsNone(c["open_jobs"])                      # counted during the search itself
        self.assertEqual(web.calls, [])                        # no feed was asked

    def test_name_in_settings_workday_is_counted(self):
        base = "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs"
        self.web({base: {"total": 2100, "jobPostings": [{"title": "Senior TPM"}, {"title": "GPU Architect"}]}})
        c = cl.lookup("NVIDIA", SETTINGS, no_search)["candidates"][0]
        self.assertEqual((c["open_jobs"], c["samples"]), (2100, ["Senior TPM", "GPU Architect"]))

    def test_found_on_greenhouse(self):
        web = self.web({"https://boards-api.greenhouse.io/v1/boards/acmerobotics/jobs": GH_JOBS})
        res = cl.lookup("Acme Robotics", SETTINGS, no_search)
        self.assertEqual(res["step"], "b")
        c = res["candidates"][0]
        self.assertEqual((c["name"], c["system"], c["ref"], c["open_jobs"]),
                         ("Acme Robotics", "Greenhouse", "acmerobotics", 4))
        self.assertEqual(len(c["samples"]), 3)
        self.assertEqual(c["entry"], {"name": "Acme Robotics", "board": "greenhouse", "board_id": "acmerobotics"})
        # at most 2 tries per system, and SmartRecruiters stopped at robots.txt without a request
        for host in ("api.ashbyhq.com", "api.lever.co", "apply.workable.com"):
            self.assertLessEqual(sum(host in u for u in web.calls), 2, host)
        self.assertTrue(any("SmartRecruiters: its robots.txt" in t for t in res["tried"]))

    def test_found_on_ashby(self):
        self.web({"https://api.ashbyhq.com/posting-api/job-board/acme": {"jobs": [{"title": "Senior TPM"}]},
                  "https://jobs.ashbyhq.com/acme": "<html><title>Acme Jobs</title></html>"})
        c = cl.lookup("Acme", SETTINGS, no_search)["candidates"][0]
        self.assertEqual((c["name"], c["system"], c["ref"], c["open_jobs"], c["samples"]),
                         ("Acme", "Ashby", "acme", 1, ["Senior TPM"]))

    def test_needs_the_web_search(self):
        page = "https://globex.wd1.myworkdayjobs.com/en-US/Globex_Careers"
        self.web({"https://globex.wd1.myworkdayjobs.com/wday/cxs/globex/Globex_Careers/jobs":
                  {"total": 57, "jobPostings": [{"title": "Program Manager"}]}})
        calls = []

        def search(name, settings):
            calls.append(name)
            return page, 0.03, ""
        res = cl.lookup("Globex", SETTINGS, search)
        self.assertEqual((calls, res["step"], res["cost"]), (["Globex"], "c", 0.03))
        c = res["candidates"][0]
        self.assertEqual((c["board"], c["open_jobs"], c["entry"]["site"]), ("workday", 57, "Globex_Careers"))
        self.assertTrue(res["tried"][-1].startswith("Web search ($0.03): found"))

    def test_two_possible_companies(self):
        self.web({"https://boards-api.greenhouse.io/v1/boards/acme/jobs":
                  {"jobs": [{"title": "Nurse", "company_name": "Acme Health"}]},
                  "https://api.lever.co/v0/postings/acme": [{"text": "Senior TPM"}, {"text": "Engineer"}],
                  "https://jobs.lever.co/acme": "<html><title>Acme</title></html>"})
        res = cl.lookup("Acme", SETTINGS, no_search)
        names = [(c["name"], c["system"]) for c in res["candidates"]]
        self.assertEqual(names, [("Acme", "Lever"), ("Acme Health", "Greenhouse")])   # exact name first

    def test_empty_board_is_not_a_match(self):
        self.web({"https://apply.workable.com/api/v1/widget/accounts/clay": {"name": "Clay", "jobs": []}})
        res = cl.lookup("Clay", SETTINGS, lambda n, s: ("", 0.01, "no page"))
        self.assertEqual((res["step"], res["candidates"]), ("c", []))
        self.assertTrue(any("lists no open jobs" in x for x in res["tried"]))

    def test_not_found_anywhere(self):
        self.web({})
        res = cl.lookup("Nonexistent Co", SETTINGS, lambda n, s: ("", 0.02, "the web search found no careers "
                                                                       "page it was sure of"))
        self.assertEqual(res["candidates"], [])
        tried = " | ".join(res["tried"])
        for step in ("settings.yaml", "Greenhouse", "Ashby", "Lever", "SmartRecruiters", "Workable", "Web search ($0.02)"):
            self.assertIn(step, tried)


class TestConfirmAndRemember(Base):
    def test_lookup_waits_then_confirmed_match_is_remembered(self):
        self.web({"https://boards-api.greenhouse.io/v1/boards/acmerobotics/jobs": GH_JOBS})
        state = cs.new_state({"url": "", "query": "Acme Robotics", "name": "Acme Robotics", "period": "10"})
        cl.start(state, SETTINGS, no_search)
        self.assertEqual(state["status"], "confirm_company")   # nothing read before confirmation
        cl.choose(state, 0)
        self.assertEqual(state["params"]["entry"]["board_id"], "acmerobotics")
        self.assertEqual(state["params"]["url"], "https://job-boards.greenhouse.io/acmerobotics")
        self.assertEqual(cl.remembered("acme robotics")["ref"], "acmerobotics")
        src = cs.from_chosen(state["params"]["entry"], SETTINGS, state["params"]["url"])
        self.assertEqual((src["board"], src["in_settings"]), ("greenhouse", False))
        cl.forget("acmerobotics")
        self.assertIsNone(cl.remembered("Acme Robotics"))

    def test_not_found_asks_for_the_link(self):
        self.web({})
        state = cs.new_state({"url": "", "query": "Nobody", "name": "Nobody", "period": "10"})
        cl.start(state, SETTINGS, lambda n, s: ("", 0.0, "no page"))
        self.assertEqual(state["status"], "failed")
        self.assertTrue(state["need_name_link"])
        self.assertIn("paste the company's careers page link", state["error"])

    def test_chosen_board_in_settings_uses_its_settings(self):
        src = cs.from_chosen({"name": "Apple", "board": "apple"}, SETTINGS)
        self.assertTrue(src["in_settings"])


if __name__ == "__main__":
    unittest.main()
