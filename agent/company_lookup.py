"""Find a company's job board from its name, for "Search a careers page" (the field takes a name or a link).

Order, stopping at the first step that finds something:
a. a company in settings.yaml with that name: its board settings are used;
b. the public job feeds of Greenhouse, Ashby, Lever, SmartRecruiters and Workable, trying the name's
   likely board names (at most TRIES_PER_SYSTEM per system), with the readers' usual pacing and robots.txt;
c. only if a and b find nothing: one Claude API web search (models.scoring, max_uses 1) for the company's
   official careers page, then careers_search.resolve finds the job board behind it, as for a pasted link.

What was found is shown for confirmation before anything is read. A confirmed match is remembered in
data/careers_known_companies.json (never settings.yaml), so the same name skips the lookup next time.
Nothing is guessed: if no step finds the company, the person is asked for the careers link.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import List, Optional, Tuple

import requests

from . import site_readers
from .careers_search import (BOARD_NAMES, NeedsLink, SearchError, _host, _page_name, _slug, label_for,
                             name_match, resolve)
from .config import DATA_DIR
from .robots import RobotsDisallowed

KNOWN_FILE = DATA_DIR / "careers_known_companies.json"
FEED_SYSTEMS = ("greenhouse", "ashby", "lever", "smartrecruiters", "workable")
TRIES_PER_SYSTEM = 2
SAMPLES = 3
CORPORATE = {"inc", "incorporated", "corp", "corporation", "llc", "ltd", "limited", "co", "company", "the",
             "plc", "gmbh"}
SYSTEM_NAMES = dict(BOARD_NAMES, smartrecruiters="SmartRecruiters")
# A last word boards often leave out ("Mistral AI" is "mistral" on Lever)
GENERIC_TAILS = {"ai", "labs", "lab", "technologies", "technology", "tech", "systems", "software", "hq", "io", "app"}


# ------------------------------------------------------------------ name or link?

def is_link(text: str) -> bool:
    """A web link (with or without https://), as opposed to a company name."""
    t = (text or "").strip()
    return bool(re.match(r"^https?://", t, re.I)) or (" " not in t and bool(re.match(r"^[\w-]+(\.[\w-]+)+(/\S*)?$", t)))


def as_link(text: str) -> str:
    t = text.strip()
    return t if re.match(r"^https?://", t, re.I) else "https://" + t


def board_names(name: str) -> List[str]:
    """Likely board names for a company name, two at most: "Mistral AI" -> mistralai, mistral;
    "Agility Robotics" -> agilityrobotics, agility-robotics; "Waymo LLC" -> waymo."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    core = [w for w in words if w not in CORPORATE] or words
    second = "".join(core[:-1]) if len(core) > 1 and core[-1] in GENERIC_TAILS else "-".join(core)
    out = ["".join(core), second]
    return [n for n in dict.fromkeys(out) if len(n) >= 2][:TRIES_PER_SYSTEM]


# ------------------------------------------------------------------ remembered matches

def known() -> dict:
    try:
        return json.loads(KNOWN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def remembered(name: str) -> Optional[dict]:
    return known().get(_slug(name))


def remember(typed: str, cand: dict) -> None:
    data = known()
    data[_slug(typed)] = dict(cand, typed=typed.strip(), confirmed_on=dt.date.today().isoformat())
    KNOWN_FILE.parent.mkdir(parents=True, exist_ok=True)
    KNOWN_FILE.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")


def forget(key: str) -> None:
    data = known()
    if data.pop(key, None) is not None:
        KNOWN_FILE.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")


# ------------------------------------------------------------------ one board: does it exist, how many jobs?

def _code(e: Exception) -> Optional[int]:
    return getattr(getattr(e, "response", None), "status_code", None)


def _titles(jobs: list, key: str = "title") -> List[str]:
    return [str(j.get(key) or "").strip() for j in jobs if isinstance(j, dict) and j.get(key)][:SAMPLES]


def _shown_name(page: str) -> str:
    try:
        name = _page_name(site_readers._request("GET", page, html=True))
        return re.sub(r"^(?:jobs|careers|open roles)\s+at\s+|\s+(?:jobs|careers)$", "", name, flags=re.I).strip()
    except Exception:  # noqa: BLE001 - the name is a nicety; the board name is shown instead
        return ""


def probe_feed(system: str, board_id: str) -> Optional[dict]:
    """One request to the system's public feed. A candidate, or None when there's no such board.
    Raises RobotsDisallowed, or requests.HTTPError for a refusal (401/403/429)."""
    req = site_readers._request
    try:
        if system == "greenhouse":
            jobs = (req("GET", f"https://boards-api.greenhouse.io/v1/boards/{board_id}/jobs") or {}).get("jobs")
            if not isinstance(jobs, list):
                return None
            shown = next((j.get("company_name") for j in jobs if isinstance(j, dict) and j.get("company_name")), "")
            from .careers_search import _greenhouse_name
            shown = shown or _greenhouse_name(board_id)
            link = f"https://job-boards.greenhouse.io/{board_id}"
        elif system == "ashby":
            data = req("GET", f"https://api.ashbyhq.com/posting-api/job-board/{board_id}")
            jobs = data.get("jobs") if isinstance(data, dict) else None
            if not isinstance(jobs, list):
                return None
            link = f"https://jobs.ashbyhq.com/{board_id}"
            shown = _shown_name(link)
        elif system == "lever":
            jobs = req("GET", f"https://api.lever.co/v0/postings/{board_id}", params={"mode": "json"})
            if not isinstance(jobs, list):
                return None
            jobs = [dict(j, title=j.get("text")) for j in jobs if isinstance(j, dict)]
            link = f"https://jobs.lever.co/{board_id}"
            shown = _shown_name(link)
        elif system == "workable":
            data = req("GET", f"https://apply.workable.com/api/v1/widget/accounts/{board_id}")
            jobs = data.get("jobs") if isinstance(data, dict) else None
            if not isinstance(jobs, list):
                return None
            shown = data.get("name") or ""
            link = f"https://apply.workable.com/{board_id}"
        elif system == "smartrecruiters":
            data = req("GET", f"https://api.smartrecruiters.com/v1/companies/{board_id}/postings", params={"limit": 3})
            jobs = data.get("content") if isinstance(data, dict) else None
            if not isinstance(jobs, list) or not data.get("totalFound"):
                return None
            return {"name": board_id, "board": "smartrecruiters", "system": "SmartRecruiters", "ref": board_id,
                    "link": f"https://jobs.smartrecruiters.com/{board_id}", "open_jobs": data.get("totalFound"),
                    "samples": _titles(jobs, "name"), "entry": None, "readable": False}
        else:
            return None
    except requests.HTTPError as e:
        if _code(e) in (401, 403, 429):
            raise
        return None                                     # 404 and the like: no board by that name
    except (RobotsDisallowed, requests.RequestException):
        raise
    except ValueError:                                  # not JSON: not a board
        return None
    name = (shown or board_id.replace("-", " ").title()).strip()
    return {"name": name, "board": system, "system": SYSTEM_NAMES[system], "ref": board_id, "link": link,
            "open_jobs": len(jobs), "samples": _titles(jobs), "readable": True,
            "entry": {"name": name, "board": system, "board_id": board_id}}


def probe_entry(entry: dict) -> Tuple[Optional[int], List[str]]:
    """Open jobs and sample titles for a settings-style entry, when one request can tell
    (feed boards and Workday); (None, []) otherwise: the search itself counts them."""
    board = entry.get("board")
    try:
        if board in ("greenhouse", "ashby", "lever", "workable") and entry.get("board_id"):
            c = probe_feed(board, entry["board_id"])
            return (c["open_jobs"], c["samples"]) if c else (None, [])
        if board == "workday":
            data = site_readers._request(
                "POST", f"https://{entry['host']}/wday/cxs/{entry['tenant']}/{entry['site']}/jobs",
                json_body={"appliedFacets": {}, "limit": SAMPLES, "offset": 0, "searchText": ""})
            return int(data.get("total") or 0), _titles(data.get("jobPostings") or [])
    except Exception:  # noqa: BLE001 - a count is a nicety; the search still runs after confirmation
        pass
    return None, []


def _ref(entry: dict) -> Tuple[str, str]:
    """(board name or address, link) for showing a settings-style entry."""
    board = entry.get("board")
    if entry.get("board_id"):
        links = {"greenhouse": "https://job-boards.greenhouse.io/{}", "ashby": "https://jobs.ashbyhq.com/{}",
                 "lever": "https://jobs.lever.co/{}", "workable": "https://apply.workable.com/{}",
                 "rippling": "https://ats.rippling.com/{}/jobs"}
        return entry["board_id"], links.get(board, "").format(entry["board_id"])
    if board == "workday":
        link = f"https://{entry['host']}/{entry['site']}"
        return link, link
    if board == "apple":
        return "jobs.apple.com", "https://jobs.apple.com"
    if board == "google":
        return "google.com/about/careers", "https://www.google.com/about/careers/applications/jobs/results"
    if board == "atlassian":
        return "atlassian.com/company/careers", "https://www.atlassian.com/company/careers"
    link = str(entry.get("url") or entry.get("host") or "")
    return link, link


def from_entry(entry: dict, how: str) -> dict:
    count, samples = probe_entry(entry)
    ref, link = _ref(entry)
    return {"name": entry.get("name", ""), "board": entry.get("board"), "system": label_for(entry).split(" (")[0],
            "ref": ref, "link": link, "open_jobs": count, "samples": samples, "entry": entry, "how": how,
            "readable": True}


# ------------------------------------------------------------------ the steps

def feeds(name: str, tried: List[str]) -> List[dict]:
    """Step b: every board found on the five public feeds, best first."""
    found, names = [], board_names(name)
    for system in FEED_SYSTEMS:
        outcome = []
        for board_id in names:
            try:
                c = probe_feed(system, board_id)
            except RobotsDisallowed:
                outcome.append("its robots.txt asks automated readers not to use it, so it wasn't checked")
                break
            except requests.HTTPError as e:
                outcome.append(f"it refused automated readers ({_code(e)}), so the agent stopped there")
                break
            except requests.RequestException as e:
                outcome.append(f"it couldn't be reached ({str(e)[:80]})")
                break
            if c and not c["open_jobs"]:
                outcome.append(f'"{board_id}" exists but lists no open jobs, so it wasn\'t used')
                continue
            if c:
                c["how"] = f"found on {c['system']}'s public job feed"
                found.append(c)
                outcome.append(f'found "{board_id}"')
                break
        tried.append(f"{SYSTEM_NAMES[system]}: " + ("; ".join(outcome) if outcome else
                                                    "no board named " + " or ".join(f'"{n}"' for n in names)))
    want = _slug(name)
    found.sort(key=lambda c: (not c["readable"], _slug(c["name"]) != want, -(c["open_jobs"] or 0)))
    return found


def web_search(name: str, settings: dict) -> Tuple[str, float, str]:
    """Step c: one Claude API web search for the official careers page. (link or "", cost, note)."""
    from . import claude_client
    prompt = (f'Find the official careers page (the page that lists open jobs) of the company "{name}". '
              "Use one web search. If you are not sure which company is meant, or can't find its careers "
              'page, answer with an empty url. Reply with ONLY a JSON object: {"url": "...", "company": '
              '"the company\'s official name"}. The url must be copied exactly from a search result.')
    m = claude_client.start_meter(float("inf"))
    claude_client.set_step("Company lookup")
    try:
        text, results = claude_client.ask_with_web_search(settings["models"]["scoring"], prompt, effort="low",
                                                          max_searches=1)
    except Exception as e:  # noqa: BLE001 - reported to the person
        return "", m.spent, f"the web search failed ({str(e)[:120]})"
    finally:
        cost = m.spent
        claude_client.stop_meter()
    url = ""
    for hit in re.finditer(r"\{[^{}]*\}", text or ""):
        try:
            url = str(json.loads(hit.group(0)).get("url") or "").strip()
            break
        except ValueError:
            continue
    seen = {_host(r["url"]) for r in results}
    if url and _host(url) not in seen:              # only a link the search really returned
        return "", cost, "the web search's answer wasn't one of its results, so it wasn't used"
    return url, cost, ("" if url else "the web search found no careers page it was sure of")


def lookup(name: str, settings: dict, search=web_search) -> dict:
    """{"candidates": [...] best first, "tried": [step notes], "cost": web search cost, "step": "a"/"b"/"c"}."""
    tried: List[str] = []
    c = name_match(settings, name)
    if c:
        return {"candidates": [from_entry(dict(c), "in your daily search (settings.yaml)")], "tried": tried,
                "cost": 0.0, "step": "a"}
    tried.append("Your daily search (settings.yaml): no company by that name")
    found = feeds(name, tried)
    if found:
        return {"candidates": found, "tried": tried, "cost": 0.0, "step": "b"}
    url, cost, note = search(name, settings)
    if not url:
        tried.append(f"Web search (${cost:.2f}): {note}")
        return {"candidates": [], "tried": tried, "cost": cost, "step": "c"}
    try:
        src = resolve(url, settings, name)
    except (NeedsLink, SearchError) as e:
        tried.append(f"Web search (${cost:.2f}): found {url}, but {str(e)[:200]}")
        return {"candidates": [], "tried": tried, "cost": cost, "step": "c"}
    entry = src["entry"]
    cand = from_entry(entry, f"careers page found by web search: {url}")
    if src["board"] in ("links", "careers_page"):
        cand["link"] = url
    cand["page"] = url
    tried.append(f"Web search (${cost:.2f}): found {url}")
    return {"candidates": [cand], "tried": tried, "cost": cost, "step": "c"}


def start(state: dict, settings: dict, search=web_search) -> dict:
    """Runs in the background for a name typed into the search field; leaves the state waiting for
    confirmation (status confirm_company) or failed with the steps tried."""
    from . import careers_search
    name = state["params"]["name"]
    from .personal import is_blocked
    if is_blocked(name) and not state["params"].get("confirmed_blocked"):
        state.update(status="blocked", progress="", error=f"{name} is on your exclusion list (personal.blocked in "
                     "settings.yaml). Do you want to search it anyway?")
        careers_search.save(state)
        return state
    try:
        state["progress"] = f'Looking up "{name}"'
        careers_search.save(state)
        res = lookup(name, settings, search)
        state["lookup"] = res
        if not res["candidates"]:
            state.update(status="failed", progress="", need_name_link=True,
                         error=f'The agent couldn\'t find "{name}". It tried: ' + "; ".join(res["tried"]) +
                               ". Please paste the company's careers page link instead.")
        else:
            state.update(status="confirm_company", progress="", offer=0)
    except Exception as e:  # noqa: BLE001 - shown on the page
        state.update(status="failed", progress="", error=f"The lookup failed unexpectedly ({str(e)[:200]}).")
    careers_search.save(state)
    return state


def choose(state: dict, index: int) -> dict:
    """The person confirmed candidate `index`: remember it and set the search up to read that board."""
    cand = state["lookup"]["candidates"][index]
    if not cand.get("readable") or not cand.get("entry"):
        raise SearchError(f"{cand['name']} uses {cand['system']}, which asks automated readers not to read it, "
                          "so the agent can't search it.")
    remember(state["params"]["name"], cand)
    use(state, cand, f'You confirmed "{state["params"]["name"]}" as {cand["name"]} on {cand["system"]} '
                     f'({cand["how"]}). Remembered: the same name skips the lookup next time.')
    return state


def use(state: dict, cand: dict, note: str) -> None:
    prm = state["params"]
    prm.update(entry=cand["entry"], url=cand.get("page") or cand["link"], company=cand["name"])
    state.update(status="reading", progress="Starting…")
    if note:
        state["notes"].append(note)
