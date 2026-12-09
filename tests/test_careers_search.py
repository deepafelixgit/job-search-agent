"""Offline tests for "Search a careers page" (saved sample pages and feeds; no network, no API).

Covers: recognizing the job system from a link and from a company's careers page, the level checkboxes,
EPM titles (including titles with no level word), the time periods and the "No posting date shown"
group, the score cutoff, not re-scoring saved postings, adding a company to settings.yaml, reading a
plain careers page politely, and the Create button sending results to the same queue as the daily list.

Run:  .venv/bin/python -m unittest discover tests
"""
import datetime as dt
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests
import yaml

from agent import careers_search as cs, db, fetchers
from agent.filters import Filter, LEVEL_NOT_IN_TITLE
from agent.fetchers import Posting

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures" / "careers"
EXAMPLE = yaml.safe_load((ROOT / "settings.example.yaml").read_text(encoding="utf-8"))
SETTINGS = dict(EXAMPLE, companies=[])
TODAY = dt.date.today()
SAVED_ON = dt.date(2026, 12, 6)          # the day the samples were saved; their dates are moved to today


def shifted(text: str) -> str:
    """The sample's dates, moved so they are as old relative to today as on the day they were saved."""
    delta = TODAY - SAVED_ON
    return re.sub(r"20\d\d-\d\d-\d\d", lambda m: (dt.date.fromisoformat(m.group(0)) + delta).isoformat(), text)


def fixture(name: str) -> str:
    return shifted((FIX / name).read_text(encoding="utf-8"))


def days_ago(n: int) -> str:
    return (TODAY - dt.timedelta(days=n)).isoformat()


def posting(title, posted=None, loc="San Jose, CA", pay=None, sid=None, company="Acme"):
    return Posting(company=company, source_id=sid or title, title=title, locations=[loc], url=f"https://x/{sid or title}",
                   description="Lead programs. " * 50, pay_top=pay, posted=posted)


# ------------------------------------------------------------------ recognizing the job system

class FromURL(unittest.TestCase):
    def test_each_job_system(self):
        cases = {
            "https://job-boards.greenhouse.io/acme": {"board": "greenhouse", "board_id": "acme"},
            "https://boards.greenhouse.io/acme/jobs/123": {"board": "greenhouse", "board_id": "acme"},
            "https://boards.greenhouse.io/embed/job_board?for=acme": {"board": "greenhouse", "board_id": "acme"},
            "https://jobs.ashbyhq.com/nimbus": {"board": "ashby", "board_id": "nimbus"},
            "https://jobs.lever.co/orbit": {"board": "lever", "board_id": "orbit"},
            "https://vela.wd5.myworkdayjobs.com/en-US/Vela_Careers": {"board": "workday", "host": "vela.wd5.myworkdayjobs.com",
                                                                      "tenant": "vela", "site": "Vela_Careers"},
            "https://wd1.myworkdaysite.com/recruiting/acme/External": {"board": "workday", "host": "wd1.myworkdaysite.com",
                                                                       "tenant": "acme", "site": "External"},
            "https://helio.eightfold.ai/careers": {"board": "eightfold", "url": "https://helio.eightfold.ai"},
            "https://apply.workable.com/huggingface/": {"board": "workable", "board_id": "huggingface"},
            "https://ats.rippling.com/rippling/jobs": {"board": "rippling", "board_id": "rippling"},
            "https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs":
                {"board": "oracle", "host": "https://eeho.fa.us2.oraclecloud.com", "site": "CX_1"},
            "https://jobs.apple.com/en-us/search?team=hardware": {"board": "apple"},
            "https://www.apple.com/careers/us/": {"board": "apple"},
            "https://www.google.com/about/careers/applications/jobs/results": {"board": "google"},
        }
        for url, want in cases.items():
            self.assertEqual(cs.from_url(url), want, url)

    def test_a_company_site_is_not_recognized_from_the_link_alone(self):
        self.assertIsNone(cs.from_url("https://stellar.example.com/careers"))

    def test_unsupported_sites_say_why(self):
        for url in ("https://jobs.smartrecruiters.com/Quanta", "https://www.linkedin.com/jobs/view/1"):
            with self.assertRaises(cs.SearchError):
                cs.resolve(url, SETTINGS)


class FromCompanyPage(unittest.TestCase):
    def test_each_embedded_job_system(self):
        cases = {"company_greenhouse.html": {"board": "greenhouse", "board_id": "acmerobotics"},
                 "company_ashby.html": {"board": "ashby", "board_id": "nimbus"},
                 "company_lever.html": {"board": "lever", "board_id": "orbit"},
                 "company_workday.html": {"board": "workday", "host": "vela.wd5.myworkdayjobs.com",
                                          "tenant": "vela", "site": "Vela_Careers"},
                 "company_eightfold.html": {"board": "eightfold", "url": "https://helio.eightfold.ai"}}
        for name, want in cases.items():
            self.assertEqual(cs.from_page(fixture(name)), want, name)

    def test_the_job_site_a_careers_page_links_to(self):
        self.assertEqual(cs.from_page(fixture("company_links_out.html"), "https://www.example.com/careers/"),
                         {"board": "apple"})

    def test_smartrecruiters_behind_a_page_is_reported(self):
        with self.assertRaises(cs.SearchError):
            cs.from_page(fixture("company_smartrecruiters.html"))

    def resolve(self, page, url="https://stellar.example.com/careers", **kw):
        with mock.patch("agent.site_readers._request", lambda *a, **k: page):
            return cs.resolve(url, SETTINGS, **kw)

    def test_company_page_uses_the_job_system_behind_it(self):
        src = self.resolve(fixture("company_ashby.html"))
        self.assertEqual((src["board"], src["entry"]["board_id"], src["entry"]["name"]), ("ashby", "nimbus", "Nimbus AI"))
        self.assertIn("Ashby", src["label"])

    def test_greenhouse_hosted_site_already_in_the_daily_search_uses_its_entry(self):
        settings = dict(SETTINGS, companies=SETTINGS["companies"] + [
            {"name": "Lumen Drive", "board": "greenhouse", "board_id": "lumendrive"}])
        with mock.patch("agent.site_readers._request", lambda *a, **k: fixture("company_greenhouse_hosted.html")), \
             mock.patch.object(cs, "_greenhouse_name", side_effect=AssertionError("no probe needed")):
            src = cs.resolve("https://careers.withlumendrive.com/", settings)
        self.assertEqual((src["board"], src["entry"]["board_id"], src["in_settings"]),
                         ("greenhouse", "lumendrive", True))

    def test_greenhouse_hosted_site_finds_its_public_board(self):
        tried = []

        def name(board_id):
            tried.append(board_id)
            return "Lumen Drive" if board_id == "lumendrive" else ""
        with mock.patch.object(cs, "_greenhouse_name", name):
            found = cs.greenhouse_site(fixture("company_greenhouse_hosted.html"), "https://careers.withlumendrive.com/")
        self.assertEqual(found, {"board": "greenhouse", "board_id": "lumendrive"})
        self.assertLessEqual(len(tried), 4)

    def test_a_page_not_on_greenhouse_is_not_probed(self):
        with mock.patch.object(cs, "_greenhouse_name", side_effect=AssertionError("probed")):
            self.assertIsNone(cs.greenhouse_site(fixture("plain_careers.html"), "https://www.example.com/careers"))

    def test_page_with_a_built_in_job_list(self):
        src = self.resolve(fixture("nextjs_careers.html"), url="https://cursor.com/careers")
        self.assertEqual((src["board"], src["entry"]["url"]), ("careers_page", "https://cursor.com/careers"))

    def test_page_with_no_job_system_is_read_directly(self):
        src = self.resolve(fixture("plain_careers.html"), company_name="Stellar Devices")
        self.assertEqual((src["board"], src["entry"]["name"]), ("links", "Stellar Devices"))
        self.assertEqual(cs.BOARD_NAMES["links"], "the careers page directly")

    def test_a_company_already_in_settings_uses_its_entry(self):
        settings = dict(SETTINGS, companies=[{"name": "Acme Robotics", "board": "greenhouse", "board_id": "acmerobotics"}])
        src = cs.resolve("https://job-boards.greenhouse.io/acmerobotics", settings)
        self.assertTrue(src["in_settings"])
        self.assertEqual(src["entry"]["name"], "Acme Robotics")

    def test_a_refusing_site_is_reported_not_worked_around(self):
        resp = requests.Response()
        resp.status_code = 403
        err = requests.HTTPError("403", response=resp)
        with mock.patch("agent.site_readers._request", side_effect=err):
            with self.assertRaisesRegex(cs.SearchError, "doesn't work around"):
                cs.resolve("https://stellar.example.com/careers", SETTINGS)


# ------------------------------------------------------------------ levels and titles

class Levels(unittest.TestCase):
    F = Filter(SETTINGS)
    TITLES = ["Staff Technical Program Manager", "Principal Engineering Program Manager", "Lead TPM, Platform",
              "Senior Staff Technical Program Manager", "Senior Technical Program Manager", "Sr. EPM, Display",
              "Engineering Program Manager - Camera", "Senior Manager, Technical Program Management",
              "Director, Engineering Program Management", "Head of Technical Program Management"]

    def kept(self, staff, senior):
        return [t for t in self.TITLES if self.F.search_check(posting(t), staff, senior)[0]]

    def test_staff_and_above_only(self):
        self.assertEqual(self.kept(True, False), self.TITLES[:4] + ["Engineering Program Manager - Camera"])

    def test_senior_only(self):
        self.assertEqual(self.kept(False, True), ["Senior Technical Program Manager", "Sr. EPM, Display",
                                                  "Engineering Program Manager - Camera"])

    def test_both(self):
        self.assertEqual(self.kept(True, True), self.TITLES[:7])

    def test_manager_and_director_titles_are_never_included(self):
        for t in self.TITLES[7:]:
            self.assertFalse(self.F.search_check(posting(t), True, True)[0], t)

    def test_epm_counts_the_same_as_tpm(self):
        for a, b in [("Senior Technical Program Manager", "Senior Engineering Program Manager"),
                     ("Staff TPM", "Staff EPM"), ("Technical Program Manager - Audio", "Engineering Program Manager - Audio")]:
            self.assertEqual(self.F.search_check(posting(a), True, True), self.F.search_check(posting(b), True, True))

    def test_no_level_word_is_kept_and_marked(self):
        ok, why = self.F.search_check(posting("Engineering Program Manager - Camera"), True, True)
        self.assertEqual((ok, why), (True, LEVEL_NOT_IN_TITLE))
        self.assertTrue(self.F.search_check(posting("Program Manager, Engineering"), True, True)[0])

    def test_no_level_word_with_low_posted_pay_is_dropped(self):
        self.assertFalse(self.F.search_check(posting("Engineering Program Manager - Camera", pay=150000), True, True)[0])

    def test_daily_filters_still_apply(self):
        for p in [posting("Senior Technical Program Manager, Validation"), posting("Senior TPM", loc="London, UK"),
                  posting("Senior Program Manager"), posting("Technical Program Manager II")]:
            self.assertFalse(self.F.search_check(p, True, True)[0], p.title)
        self.assertTrue(self.F.search_check(posting("Technical Program Manager II", pay=250000), True, True)[0])

    def test_daily_run_keeps_no_level_epm_titles(self):
        ok, why = self.F.check(posting("Engineering Program Manager - Camera"))
        self.assertEqual((ok, why), (True, LEVEL_NOT_IN_TITLE))
        self.assertFalse(self.F.check(posting("Engineering Program Manager - Camera", pay=150000))[0])
        self.assertFalse(self.F.check(posting("Program Manager"))[0])         # not a TPM/EPM title: unchanged


# ------------------------------------------------------------------ the time period

class Period(unittest.TestCase):
    def test_each_option(self):
        today = dt.date(2026, 12, 6)
        for days in (3, 7, 10, 14, 30):
            a, b, label = cs.period_dates(str(days), today=today)
            self.assertEqual((a, b, label), ((today - dt.timedelta(days=days)).isoformat(), "2026-12-06", f"Last {days} days"))

    def test_custom_dates(self):
        self.assertEqual(cs.period_dates("custom", "2026-11-20", "2026-12-06"), ("2026-11-20", "2026-12-06", "Nov 20 to Dec 6"))
        with self.assertRaises(cs.SearchError):
            cs.period_dates("custom", "2026-12-06", "2026-11-20")
        with self.assertRaises(cs.SearchError):
            cs.period_dates("custom", "", "")

    def test_missing_date_is_never_recent(self):
        self.assertIsNone(cs.in_period(None, "2026-11-26", "2026-12-06"))
        self.assertTrue(cs.in_period("2026-12-01", "2026-11-26", "2026-12-06"))
        self.assertFalse(cs.in_period("2026-11-25", "2026-11-26", "2026-12-06"))
        self.assertFalse(cs.in_period("2026-12-07", "2026-11-26", "2026-12-06"))


# ------------------------------------------------------------------ the whole search

class Search(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(db, "DB_FILE", self.tmp / "jobs.db"), mock.patch.object(db, "DATA_DIR", self.tmp),
                        mock.patch.object(cs, "SEARCH_DIR", self.tmp / "searches"),
                        mock.patch.object(cs, "cost_per_posting", lambda: 0.01),
                        mock.patch("agent.resume.resume_text", lambda p: "resume"),
                        mock.patch("agent.config.resume_path", lambda s: Path("resume.docx"))]
        for p in self.patches:
            p.start()
        self.scored = []

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def fake_score(self, model, resume, p):
        self.scored.append(p.title)
        return {"score": 4 if "Silicon" in p.title else 8, "reason": "Good fit. Strong match."}

    def search(self, postings, period="10", staff=True, senior=True, **kw):
        source = {"entry": {"name": "Acme", "board": "greenhouse", "board_id": "acme"}, "board": "greenhouse",
                  "label": "Greenhouse (board: acme)", "in_settings": False, "html": ""}
        state = cs.new_state(dict({"url": "https://job-boards.greenhouse.io/acme", "staff": staff, "senior": senior,
                                   "period": period}, **kw))
        with mock.patch.object(cs, "resolve", lambda *a, **k: source), \
             mock.patch.object(cs, "read", lambda *a, **k: (postings, [])), \
             mock.patch("agent.scorer.score_posting", self.fake_score):
            return cs.run(state, SETTINGS)

    def feed(self):
        data = json.loads(fixture("greenhouse_feed.json"))
        return [fetchers.greenhouse_posting("Acme", j) for j in data["jobs"]]

    def test_feed_results(self):
        s = self.search(self.feed())
        self.assertEqual(s["status"], "done")
        # found 8; kept: EPM Camera (no level, Cupertino), Staff TPM, Senior TPM, the older Senior TPM (out of period)
        self.assertEqual((s["counts"]["found"], s["counts"]["matched"], s["counts"]["in_period"]), (8, 4, 3))
        self.assertEqual(sorted(self.scored), ["Engineering Program Manager - Camera", "Senior Technical Program Manager",
                                               "Staff Technical Program Manager"])
        dated, undated = cs.shown_items(s)
        self.assertEqual(len(dated), 3)
        camera = next(i for i in dated if "Camera" in i["title"])
        self.assertTrue(camera["level_not_in_title"])
        self.assertEqual(camera["date_kind"], "first published date")
        saved = db.get_postings([camera["uid"]])[0]
        self.assertEqual((saved["source"], saved["run_date"]), ("careers page search", TODAY.isoformat()))

    def test_score_cutoff_and_no_date_group(self):
        ps = [posting("Senior TPM, Silicon", days_ago(1)),          # scores 4: below 6
              posting("Staff TPM", days_ago(2)), posting("Senior EPM, Audio", None)]
        s = self.search(ps)
        dated, undated = cs.shown_items(s)
        self.assertEqual([i["title"] for i in dated], ["Staff TPM"])
        self.assertEqual([i["title"] for i in undated], ["Senior EPM, Audio"])
        self.assertEqual((s["counts"]["scored"], s["counts"]["shown"], s["counts"]["below_cutoff"]), (3, 2, 1))

    def test_each_period_limits_what_is_scored(self):
        ps = [posting(f"Staff TPM {n}", days_ago(n), sid=str(n)) for n in (1, 5, 9, 12, 20, 40)]
        for period, want in (("3", 1), ("7", 2), ("10", 3), ("14", 4), ("30", 5)):
            s = self.search(ps, period=period)
            self.assertEqual(s["counts"]["in_period"], want, period)
        self.assertEqual(len(self.scored), 5)              # each posting scored once, never again
        self.scored = []
        s = self.search([posting("Staff TPM x", days_ago(25), sid="x"), posting("Staff TPM y", days_ago(2), sid="y")],
                        period="custom", date_from=days_ago(30), date_to=days_ago(20))
        self.assertEqual([i["title"] for i in s["items"]], ["Staff TPM x"])

    def test_saved_postings_are_not_scored_again(self):
        p = posting("Staff TPM", days_ago(1))
        db.save_posting(p, "senior-level title", 9, "Already scored.", days_ago(3), "now")
        s = self.search([p, posting("Senior TPM", days_ago(1))])
        self.assertEqual(self.scored, ["Senior TPM"])
        old = next(i for i in s["items"] if i["title"] == "Staff TPM")
        self.assertEqual((old["score"], old["existing_on"], old["status"]), (9, days_ago(3), "already scored"))

    def test_more_than_20_waits_for_score_them(self):
        ps = [posting(f"Staff TPM {n}", days_ago(1), sid=str(n)) for n in range(21)]
        s = self.search(ps)
        self.assertEqual((s["status"], s["counts"]["to_score"], s["estimate"]), ("needs_confirm", 21, 0.21))
        self.assertEqual(self.scored, [])
        with mock.patch("agent.scorer.score_posting", self.fake_score):
            s = cs.score(cs.load(s["id"]), SETTINGS)
        self.assertEqual((s["status"], len(self.scored)), ("done", 21))

    def test_let_me_pick_waits_and_scores_only_the_checked_ones(self):
        ps = [posting("Staff TPM", days_ago(1)), posting("Senior TPM", days_ago(2)), posting("Staff EPM", None)]
        s = self.search(ps, pick=True)
        self.assertEqual(s["status"], "needs_confirm")
        self.assertEqual(self.scored, [])
        waiting = cs.waiting_items(s)
        self.assertEqual([i["title"] for i in waiting], ["Staff TPM", "Senior TPM", "Staff EPM"])
        chosen = [i["uid"] for i in waiting if i["title"] != "Senior TPM"]
        with mock.patch("agent.scorer.score_posting", self.fake_score):
            s = cs.score(cs.load(s["id"]), SETTINGS, chosen=chosen)
        self.assertEqual(sorted(self.scored), ["Staff EPM", "Staff TPM"])
        self.assertEqual((s["counts"]["scored"], s["counts"]["not_chosen"]), (2, 1))
        self.assertEqual(db.get_postings([i["uid"] for i in waiting if i["title"] == "Senior TPM"]), [])
        dated, undated = cs.shown_items(s)
        self.assertEqual(([i["title"] for i in dated], [i["title"] for i in undated]), (["Staff TPM"], ["Staff EPM"]))

    def test_while_picking_the_ones_scored_earlier_are_shown_best_first(self):
        old = [posting("Staff TPM A", days_ago(3)), posting("Staff TPM B", days_ago(2)), posting("Staff TPM C", days_ago(1))]
        for p, score in zip(old, (7, 9, 5)):
            db.save_posting(p, "senior-level title", score, "Scored earlier.", days_ago(1), "now")
        s = self.search(old + [posting("Senior TPM new", days_ago(1))], pick=True)
        self.assertEqual(s["status"], "needs_confirm")
        dated, _ = cs.shown_items(s)
        self.assertEqual([(i["title"], i["score"]) for i in dated], [("Staff TPM B", 9), ("Staff TPM A", 7)])
        self.assertEqual([i["title"] for i in cs.waiting_items(s)], ["Senior TPM new"])
        self.assertEqual(self.scored, [])

    def test_without_pick_up_to_20_are_scored_right_away(self):
        s = self.search([posting("Staff TPM", days_ago(1))])
        self.assertEqual((s["status"], self.scored), ("done", ["Staff TPM"]))

    def test_levels_from_the_checkboxes(self):
        ps = [posting("Staff TPM", days_ago(1)), posting("Senior TPM", days_ago(1))]
        self.assertEqual([i["title"] for i in self.search(ps, senior=False)["items"]], ["Staff TPM"])
        self.assertEqual([i["title"] for i in self.search(ps, staff=False)["items"]], ["Senior TPM"])

    def test_blocked_company_asks_first(self):
        with mock.patch.object(cs, "is_blocked", lambda name: True):
            s = self.search([posting("Staff TPM", days_ago(1))])
        self.assertEqual(s["status"], "blocked")
        self.assertIn("exclusion list", s["error"])
        self.assertEqual(self.scored, [])


class ReadingAPlainPage(unittest.TestCase):
    PAGES = {"https://stellar.example.com/careers/epm-camera": "posting_epm_camera.html",
             "https://stellar.example.com/careers/senior-tpm-silicon": "posting_senior_tpm.html"}

    def test_links_to_postings_are_read_one_at_a_time(self):
        asked = []

        def fake(method, url, **kw):
            asked.append(url)
            return fixture(self.PAGES[url])
        with mock.patch("agent.site_readers._request", fake), mock.patch.object(cs.time, "sleep"):
            found, notes = cs.read_links("https://stellar.example.com/careers", fixture("plain_careers.html"),
                                         "Stellar Devices", SETTINGS)
        self.assertEqual(sorted(asked), sorted(self.PAGES))            # only the program-manager links
        self.assertEqual([p.title for p in found], ["Engineering Program Manager - Camera",
                                                    "Senior Technical Program Manager, Silicon"])
        self.assertEqual(found[0].posted, days_ago(2))

    def test_a_refusal_stops_the_search(self):
        resp = requests.Response()
        resp.status_code = 429
        with mock.patch("agent.site_readers._request", side_effect=requests.HTTPError("429", response=resp)), \
             mock.patch.object(cs.time, "sleep"):
            found, notes = cs.read_links("https://stellar.example.com/careers", fixture("plain_careers.html"), "S", SETTINGS)
        self.assertEqual(found, [])
        self.assertTrue(any("refused" in n and "never works around" in n for n in notes))


class PickPage(unittest.TestCase):
    def test_the_pick_list_and_score_checked_button(self):
        import app as webapp
        item = {"uid": "Acme|1", "company": "Acme", "title": "Engineering Program Manager - Camera", "location": "San Jose, CA",
                "url": "https://x/1", "pay_top": None, "posted": days_ago(1), "date_kind": "published date", "days": 1,
                "why": LEVEL_NOT_IN_TITLE, "level_not_in_title": True, "in_period": True, "score": None, "reason": "",
                "existing_on": None, "status": "to score"}
        state = {"id": "abcdef0123", "status": "needs_confirm", "company": "Acme",
                 "params": {"url": "https://x", "staff": True, "senior": True, "period": "10", "pick": True},
                 "period": {"label": "Last 10 days"}, "source": {"board": "greenhouse", "label": "Greenhouse", "in_settings": False},
                 "counts": {"found": 1, "matched": 1, "in_period": 1, "no_date": 0, "already": 0, "to_score": 1},
                 "estimate": 0.01, "unit_cost": 0.01, "cost": 0, "notes": [], "items": [item]}
        client, env = webapp.app.test_client(), {"REMOTE_ADDR": "127.0.0.1"}
        with mock.patch.object(webapp.careers_search, "load", lambda sid: dict(state)):
            page = client.get("/careers-search/abcdef0123", environ_base=env).get_data(as_text=True)
        self.assertIn('name="pick_uid" value="Acme|1" checked', page)
        self.assertIn("Score checked", page)
        with mock.patch.object(webapp.careers_search, "load", lambda sid: dict(state)), \
             mock.patch.object(webapp.careers_search, "save"), \
             mock.patch.object(webapp, "code_is_stale", lambda: False), \
             mock.patch.object(webapp.threading, "Thread") as thread:
            client.post("/careers-search/abcdef0123/score", data={"pick_uid": ["Acme|1"], "csrf": webapp.CSRF_TOKEN},
                        environ_base=env)
            r = client.post("/careers-search/abcdef0123/score", data={"csrf": webapp.CSRF_TOKEN}, environ_base=env)
        self.assertEqual(thread.call_count, 1)                   # the empty choice didn't start scoring
        self.assertEqual(thread.call_args.kwargs["kwargs"], {"chosen": ["Acme|1"]})
        self.assertIn("check+at+least+one", r.headers["Location"])


class AddToDailySearch(unittest.TestCase):
    def test_entry_is_added_to_the_companies_list_keeping_comments(self):
        tmp = Path(tempfile.mkdtemp())
        f = tmp / "settings.yaml"
        f.write_text("# my settings\ncompanies:\n  # AI\n  - {name: Old, board: ashby, board_id: old}   # note\n\n"
                     "# ----\nrole_titles:\n  - TPM\n", encoding="utf-8")
        state = {"company": "Nimbus AI", "source": {"board": "ashby", "in_settings": False,
                                                    "entry": {"name": "Nimbus AI", "board": "ashby", "board_id": "nimbus"}}}
        line, why = cs.daily_entry(state)
        self.assertEqual(line, "  - {name: Nimbus AI, board: ashby, board_id: nimbus}")
        with mock.patch.object(cs, "DATA_DIR", tmp):
            cs.add_to_settings(line, "Nimbus AI", path=f)
            with self.assertRaises(cs.SearchError):
                cs.add_to_settings(line, "Nimbus AI", path=f)
        text = f.read_text(encoding="utf-8")
        self.assertIn("# note", text)
        self.assertEqual([c["name"] for c in yaml.safe_load(text)["companies"]], ["Old", "Nimbus AI"])
        self.assertEqual(yaml.safe_load(text)["role_titles"], ["TPM"])

    def test_not_offered_for_a_page_read_directly_or_a_company_already_there(self):
        self.assertIsNone(cs.daily_entry({"company": "S", "source": {"board": "links", "in_settings": False, "entry": {}}})[0])
        self.assertIsNone(cs.daily_entry({"company": "S", "source": {"board": "ashby", "in_settings": True, "entry": {}}})[0])


class CreateButton(unittest.TestCase):
    def test_results_go_to_the_same_queue_as_the_daily_list(self):
        import app as webapp
        state = {"id": "abcdef0123", "status": "done", "params": {"url": "https://jobs.ashbyhq.com/nimbus", "staff": True,
                                                                  "senior": True, "period": "10"},
                 "company": "Nimbus AI", "period": {"from": days_ago(10), "to": TODAY.isoformat(), "label": "Last 10 days"},
                 "source": {"board": "ashby", "label": "Ashby (board: nimbus)", "in_settings": True, "entry": {}},
                 "counts": {"found": 1, "matched": 1, "in_period": 1, "no_date": 0, "already": 0, "to_score": 1,
                            "scored": 1, "shown": 1, "shown_no_date": 0, "below_cutoff": 0},
                 "min_score": 6, "cost": 0.01, "estimate": 0.01, "notes": [],
                 "items": [{"uid": "Nimbus AI|1", "company": "Nimbus AI", "title": "Engineering Program Manager - Camera",
                            "location": "Cupertino, CA", "url": "https://x/1", "pay_top": None, "posted": days_ago(1),
                            "date_kind": "published date", "days": 1, "why": LEVEL_NOT_IN_TITLE, "level_not_in_title": True,
                            "in_period": True, "score": 8, "reason": "Good fit.", "existing_on": None, "status": "scored"}]}
        client = webapp.app.test_client()
        env = {"REMOTE_ADDR": "127.0.0.1"}
        with mock.patch.object(webapp.careers_search, "load", lambda sid: state):
            page = client.get("/careers-search/abcdef0123", environ_base=env).get_data(as_text=True)
        self.assertIn('action="/create"', page)
        self.assertIn("Level not in title", page)
        self.assertIn("Create custom resume, cover letter and recruiter message", page)
        row = {"uid": "Nimbus AI|1", "company": "Nimbus AI", "title": "Engineering Program Manager - Camera", "url": "https://x/1"}
        with mock.patch.object(webapp, "load_settings", lambda: {"generation_mode": "claude_code"}), \
             mock.patch.object(webapp, "code_is_stale", lambda: False), \
             mock.patch.object(webapp.db, "get_postings", lambda uids: [row]), \
             mock.patch.object(webapp.app_queue, "add") as add, \
             mock.patch.object(webapp.claude_runner, "start", return_value=(True, "started")), \
             mock.patch.object(webapp, "generate", side_effect=AssertionError("API path used")):
            r = client.post("/create", data={"uid": "Nimbus AI|1", "run_date": TODAY.isoformat(), "csrf": webapp.CSRF_TOKEN},
                            environ_base=env)
        self.assertIn("/queue", r.headers["Location"])
        self.assertEqual([p["uid"] for p in add.call_args.args[0]], ["Nimbus AI|1"])


if __name__ == "__main__":
    unittest.main()
