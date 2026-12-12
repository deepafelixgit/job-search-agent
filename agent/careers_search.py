"""Search a careers page: the web app's "Search a careers page" section.

Paste a company's careers page or job board link; the agent finds its TPM and EPM postings at the
chosen levels, keeps those posted in the chosen period, scores them (with the daily run's scorer, so
scores are comparable) and shows the ones scoring careers_search_min_score or higher.

How a link is read:
1. The job system is recognized from the link (Greenhouse, Ashby, Lever, Workday, Eightfold, Workable,
   Rippling, Oracle, Apple, Google, Atlassian) or from a company already in settings.yaml, and the
   daily run's reader for it is used, with the same pacing and limits.
2. A company's own careers page is fetched once and searched for the job system behind it (embedded
   boards and Apply links). Failing that, its built-in job list (careers_page reader) is used.
3. Only if there is none, the page's links to single postings are read one at a time (at most
   MAX_LINKS), using each posting page's published job details. A refusal (403, 429) or a robots.txt
   "no" stops the search; it is never worked around.

Nothing here writes applications: the Create button sends postings to the same queue as the daily list.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import statistics
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
import yaml

from . import db
from .config import DATA_DIR, LOG_DIR, SETTINGS_FILE, load_settings
from .fetchers import READERS, BoardNotFound, Posting, html_to_text
from .filters import Filter
from .personal import blocked_host, is_blocked
from .robots import RobotsDisallowed

SEARCH_DIR = DATA_DIR / "careers_searches"
HISTORY_FILE = DATA_DIR / "careers_search_history.json"
MAX_LINKS = 60                     # postings read one by one from a plain careers page, at most
LINK_PAUSE = 1.0                   # seconds between those requests
AUTO_SCORE_MAX = 20                # more than this (or "Let me pick" ticked): list them and wait for "Score checked"
DEFAULT_SCORE_COST = 0.01          # USD per posting when there is no usage history yet
EIGHTFOLD_PAGES = 5                # newest-first pages for an Eightfold site not in settings.yaml
PERIODS = {"3": "Last 3 days", "7": "Last 7 days", "10": "Last 10 days", "14": "Last 14 days",
           "30": "Last 30 days", "custom": "Custom dates"}
BOARD_NAMES = {"greenhouse": "Greenhouse", "ashby": "Ashby", "lever": "Lever", "workday": "Workday",
               "eightfold": "Eightfold", "workable": "Workable", "rippling": "Rippling", "oracle": "Oracle Cloud",
               "apple": "Apple's careers site", "google": "Google's careers site",
               "atlassian": "Atlassian's careers site", "jibe": "iCIMS Jibe", "amazon_jobs": "amazon.jobs",
               "careers_page": "the job list built into the careers page", "links": "the careers page directly"}
# Which date each job system gives as "posted"
DATE_KINDS = {"greenhouse": "first published date", "ashby": "published date",
              "lever": "created date (Lever shows no published date)", "workday": "posted date",
              "eightfold": "posted date", "workable": "published date", "rippling": "created date",
              "oracle": "posted date", "apple": "posted date", "google": "date shown in search (approximate)",
              "atlassian": "updated date", "jibe": "posted date", "careers_page": "published date",
              "links": "date posted on the posting page"}
UNSUPPORTED = {
    "smartrecruiters.com": "This is a SmartRecruiters board. SmartRecruiters asks automated readers not to "
                           "read its job pages (robots.txt), so the agent doesn't search it.",
    "linkedin.com": "The agent never reads LinkedIn.",
    "indeed.com": "The agent never reads Indeed.",
    "amazon.jobs": "amazon.jobs is read by the daily search's AWS and Ring entries only (the rest of Amazon "
                   "is on your blocked list), so it isn't searched here.",
}


class SearchError(Exception):
    """A message for the person: why the search couldn't run or stopped."""


class NeedsLink(SearchError):
    """The careers page can't be read (it refuses automated readers) and its job board couldn't be
    found by name: the page asks the person for the link an Apply button opens, and remembers it."""


APPLY_LINK_HELP = ("Open any job on that site, click Apply, and paste the link of the page that opens "
                   "(often a myworkdayjobs.com, greenhouse.io, lever.co or ashbyhq.com link). The agent will "
                   "remember it, so this careers page works directly next time.")
KNOWN_SITES_FILE = DATA_DIR / "careers_known_sites.json"


# ------------------------------------------------------------------ the period

def period_dates(period: str, date_from: str = "", date_to: str = "",
                 today: Optional[dt.date] = None) -> Tuple[str, str, str]:
    """(from, to, label) as YYYY-MM-DD dates and a label such as "Last 10 days" or "Nov 20 to Dec 6"."""
    today = today or dt.date.today()
    if period == "custom":
        try:
            a, b = dt.date.fromisoformat(date_from), dt.date.fromisoformat(date_to or today.isoformat())
        except ValueError:
            raise SearchError("Please pick both a From and a To date.")
        if a > b:
            raise SearchError("The From date is after the To date.")
        fmt = lambda d: f"{d:%b} {d.day}"                         # noqa: E731
        return a.isoformat(), b.isoformat(), f"{fmt(a)} to {fmt(b)}"
    days = int(period) if period in PERIODS else 10
    return (today - dt.timedelta(days=days)).isoformat(), today.isoformat(), f"Last {days} days"


def in_period(posted: Optional[str], date_from: str, date_to: str) -> Optional[bool]:
    """True/False, or None when there's no posting date (never treated as recent)."""
    if not posted:
        return None
    return date_from <= posted[:10] <= date_to


# ------------------------------------------------------------------ recognizing the job system

def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _on(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _parts(url: str) -> List[str]:
    return [x for x in urlsplit(url).path.split("/") if x]


_LOCALE = re.compile(r"^[a-z]{2}(?:-[A-Za-z]{2})?$")
_NOT_IDS = {"embed", "js", "job_board", "jobs", "api", "v1", "boards", "posting-api", "job-board", "en", "en-us"}


def from_url(url: str) -> Optional[dict]:
    """The job system and board a link points to, without reading anything: {"board": ..., ...}."""
    host, parts, q = _host(url), _parts(url), parse_qs(urlsplit(url).query)
    first = next((p for p in parts if p.lower() not in _NOT_IDS and not _LOCALE.match(p)), "")
    if _on(host, "greenhouse.io"):
        board = (q.get("for") or [""])[0]
        if not board and host.startswith("boards-api.") and "boards" in parts:
            board = parts[parts.index("boards") + 1]
        return {"board": "greenhouse", "board_id": board or first} if (board or first) else None
    if host == "jobs.ashbyhq.com" or host == "api.ashbyhq.com":
        board = parts[-1] if host == "api.ashbyhq.com" and parts else first
        return {"board": "ashby", "board_id": board} if board else None
    if _on(host, "lever.co") and host.startswith(("jobs.", "api.")):
        board = parts[-1] if host.startswith("api.") and parts else first
        return {"board": "lever", "board_id": board} if board else None
    if _on(host, "myworkdayjobs.com") or _on(host, "myworkdaysite.com"):
        if parts[:1] == ["recruiting"] and len(parts) >= 3:          # wd1.myworkdaysite.com/recruiting/<tenant>/<site>
            return {"board": "workday", "host": host, "tenant": parts[1], "site": parts[2]}
        site = next((p for p in parts if not _LOCALE.match(p)), "")
        return {"board": "workday", "host": host, "tenant": host.split(".")[0], "site": site} if site else None
    if _on(host, "eightfold.ai"):
        return {"board": "eightfold", "url": f"https://{host}"}
    if host == "apply.workable.com" and first:
        return {"board": "workable", "board_id": first}
    if host == "ats.rippling.com" and first:
        return {"board": "rippling", "board_id": first}
    if _on(host, "oraclecloud.com") and "sites" in parts:
        return {"board": "oracle", "host": f"https://{host}", "site": parts[parts.index("sites") + 1]}
    if host == "jobs.apple.com" or (_on(host, "apple.com") and "careers" in parts):
        return {"board": "apple"}                                  # apple.com/careers lists its jobs on jobs.apple.com
    if _on(host, "google.com") and "careers" in parts:
        return {"board": "google"}
    if _on(host, "atlassian.com") and "careers" in parts:
        return {"board": "atlassian"}
    return None


# Job systems a company's own careers page may embed or link to (in order of preference)
PAGE_PATTERNS = [
    ("greenhouse", re.compile(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?"
                              r"([A-Za-z0-9_-]+)|boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)|posting-api/job-board/([A-Za-z0-9_.-]+)", re.I)),
    ("lever", re.compile(r"jobs(?:\.eu)?\.lever\.co/([A-Za-z0-9_.-]+)", re.I)),
    ("workday", re.compile(r"https?://([a-z0-9-]+\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)")),
    ("eightfold", re.compile(r"https?://([a-z0-9-]+\.eightfold\.ai)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]+)", re.I)),
    ("rippling", re.compile(r"ats\.rippling\.com/([A-Za-z0-9_-]+)", re.I)),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)", re.I)),
]


def from_page(html: str, page_url: str = "") -> Optional[dict]:
    """The job system behind a company's own careers page, from its embedded boards and Apply links."""
    found = _from_patterns(html)
    if found:
        return found
    # Otherwise: the job system most of the page's links point to (e.g. apple.com/careers -> jobs.apple.com)
    systems: Dict[str, Tuple[int, dict]] = {}
    for href in re.findall(r'(?:href|src)=["\']([^"\']+)["\']', html, re.I):
        link = urljoin(page_url, href.strip()) if page_url else href.strip()
        if not link.startswith("http") or (page_url and _host(link) == _host(page_url)):
            continue
        for domain, msg in UNSUPPORTED.items():
            if _on(_host(link), domain) and domain == "smartrecruiters.com":
                raise SearchError(msg)
        sys_ = from_url(link)
        if sys_:
            key = json.dumps(sys_, sort_keys=True)
            systems[key] = (systems.get(key, (0, sys_))[0] + 1, sys_)
    if systems:
        return max(systems.values(), key=lambda x: x[0])[1]
    return None


def _from_patterns(html: str) -> Optional[dict]:
    for board, pat in PAGE_PATTERNS:
        ids = [next((g for g in m.groups() if g), "") for m in pat.finditer(html)]
        ids = [i for i in ids if i and i.lower() not in _NOT_IDS]
        if not ids:
            continue
        best = max(set(ids), key=ids.count)
        if board == "workday":
            m = next(m for m in pat.finditer(html) if m.group(1))
            return {"board": "workday", "host": m.group(1), "tenant": m.group(1).split(".")[0], "site": m.group(2)}
        if board == "eightfold":
            return {"board": "eightfold", "url": f"https://{best}"}
        if board == "smartrecruiters":
            raise SearchError(UNSUPPORTED["smartrecruiters.com"])
        return {"board": board, "board_id": best}
    return None


def settings_match(settings: dict, url: str, found: Optional[dict]) -> Optional[dict]:
    """The company in settings.yaml that reads this board or site, if any."""
    host = _host(url)
    for c in settings.get("companies") or []:
        if found and c.get("board") == found.get("board"):
            if found.get("board_id") and str(c.get("board_id", "")).lower() == str(found["board_id"]).lower():
                return c
            if found.get("host") and _host(str(c.get("host", ""))) in (_host(str(found["host"])), found["host"]) \
                    and c.get("site", "") == found.get("site", c.get("site", "")):
                return c
            if found["board"] in ("apple", "atlassian") or \
                    (found["board"] == "google" and not c.get("only_company")):
                return c
        if found and found.get("url") and c.get("url") and _host(c["url"]) == _host(found["url"]):
            return c
        if c.get("url") and _host(c["url"]) == host and c.get("board") in ("eightfold", "jibe", "careers_page"):
            return c
    return None


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def name_match(settings: dict, name: str) -> Optional[dict]:
    """The company in settings.yaml with this name (ignoring case, spaces and punctuation)."""
    want = _slug(name)
    if not want:
        return None
    return next((c for c in settings.get("companies") or [] if _slug(c.get("name", "")) == want), None)


# A careers site hosted by Greenhouse under the company's own address (e.g. careers.withwaymo.com):
# its pages load Greenhouse's scripts or link postings with ?gh_jid=, but never name the board.
GREENHOUSE_SITE = re.compile(r"/greenhouse/[a-z_]+controller|[?&]gh_jid=", re.I)


def greenhouse_site(html: str, page_url: str, company_name: str = "") -> Optional[dict]:
    """For a Greenhouse-hosted careers site, find its public Greenhouse board by trying the company's
    name and the site's address (one feed request each, at most 4)."""
    if not GREENHOUSE_SITE.search(html or ""):
        return None
    labels = [l for l in _host(page_url).split(".")[:-1] if l not in ("www", "careers", "jobs", "job", "boards")]
    tries = [_slug(company_name), _slug(_page_name(html))] + [_slug(l) for l in labels]
    tries += [t[len(p):] for t in list(tries) for p in ("with", "join", "work") if t.startswith(p) and len(t) > len(p) + 2]
    for board_id in list(dict.fromkeys(t for t in tries if t))[:4]:
        if _greenhouse_name(board_id):
            return {"board": "greenhouse", "board_id": board_id}
    return None


# ------------------------------------------------------------------ finding a job board by name

GENERIC_LABELS = {"www", "app", "careerpuck", "careers", "career", "jobs", "job", "search", "apply", "work", "join", "boards",
                  "talent", "en", "us", "com", "co", "org", "net", "io", "ai", "hiring", "opportunities"}


PREFIXES = ("weare", "with", "join", "lifeat")         # unambiguous only: never a company name's start
SUFFIXES = ("careers", "career", "jobs")


def _trimmed(label: str) -> List[str]:
    """pinterestcareers -> pinterest, weareroku -> roku, withwaymo -> waymo, lifeatspotify -> spotify."""
    out, todo = [], [label]
    while todo:
        x = todo.pop()
        cuts = [x[len(a):] for a in PREFIXES if x.startswith(a)] + [x[:-len(a)] for a in SUFFIXES if x.endswith(a)]
        for y in cuts:
            if len(y) > 2 and y not in out:
                out.append(y)
                todo.append(y)
    return out


def name_candidates(url: str, *names: str, limit: int = 3) -> List[str]:
    """Likely board names: the company name (as typed, or from the page) and the site's address."""
    out = [_slug(n) for n in names]
    for label in re.split(r"[.-]", _host(url).lower())[:-1]:
        if label not in GENERIC_LABELS:
            out += [_slug(label)] + _trimmed(_slug(label))
    out = [n for n in dict.fromkeys(n for n in out if len(n) >= 2) if n not in GENERIC_LABELS]
    return out[:limit] if limit else out


def address_match(settings: dict, url: str) -> Optional[dict]:
    """The daily-search company named in the careers page's address (www.pinterestcareers.com,
    www.weareroku.com) or its path (app.careerpuck.com/job-board/lyft)."""
    path = [_slug(x) for x in urlsplit(url).path.split("/") if x]
    for n in name_candidates(url, limit=0) + [x for x in path if x not in GENERIC_LABELS and len(x) > 2]:
        c = name_match(settings, n)
        if c:
            return c
    return None


def _has_feed(board: str, board_id: str) -> bool:
    """One request to the job system's public feed: does this board exist?"""
    from .site_readers import _request
    try:
        if board == "greenhouse":
            return bool(_greenhouse_name(board_id))
        if board == "lever":
            return isinstance(_request("GET", f"https://api.lever.co/v0/postings/{board_id}",
                                       params={"mode": "json", "limit": 1}), list)
        if board == "ashby":
            data = _request("GET", f"https://api.ashbyhq.com/posting-api/job-board/{board_id}")
            return isinstance(data, dict) and isinstance(data.get("jobs"), list)
    except Exception:  # noqa: BLE001 - a 404 or refusal just means "not this one"
        return False
    return False


FEED_BOARDS = ("greenhouse", "lever", "ashby")      # public feeds that can be looked up by name


def find_by_name(url: str, *names: str) -> Optional[dict]:
    """The company's Greenhouse, Lever or Ashby board, found by trying likely names (at most 9 requests).
    Workday and Eightfold addresses can't be guessed this way."""
    for board_id in name_candidates(url, *names):
        for board in FEED_BOARDS:
            if _has_feed(board, board_id):
                return {"board": board, "board_id": board_id}
    return None


def known_sites() -> dict:
    try:
        return json.loads(KNOWN_SITES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def known_site(url: str) -> Optional[dict]:
    """The job board the person linked for this careers page before (see NeedsLink)."""
    return known_sites().get(_host(url))


def remember_site(page_url: str, entry: dict) -> None:
    """Remember that this careers page's jobs are on the board in `entry` (a settings-style company)."""
    sites = known_sites()
    sites[_host(page_url)] = {k: v for k, v in entry.items() if k not in ("search_from", "sweep_max_pages")}
    KNOWN_SITES_FILE.parent.mkdir(parents=True, exist_ok=True)
    KNOWN_SITES_FILE.write_text(json.dumps(sites, indent=1, sort_keys=True), encoding="utf-8")


def _page_name(html: str) -> str:
    for tag in re.findall(r"<meta[^>]+og:site_name[^>]*>", html, re.I):   # attributes in either order
        m = re.search(r'content=["\']([^"\']+)', tag, re.I)
        if m:
            return html_to_text(m.group(1)).strip()
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if m:
        title = html_to_text(m.group(1)).strip()
        parts = [p.strip() for p in re.split(r"\s+[|–—-]\s+|\s*·\s*", title) if p.strip()]
        words = [p for p in parts if not re.search(r"\b(?:careers?|jobs?|join us|work with us|open roles)\b", p, re.I)]
        return (words or parts or [""])[0]
    return ""


def _greenhouse_name(board_id: str) -> str:
    from .site_readers import _request
    try:
        return (_request("GET", f"https://boards-api.greenhouse.io/v1/boards/{board_id}") or {}).get("name", "")
    except Exception:   # noqa: BLE001 - the name is a nicety; the board's id is used instead
        return ""


def _eightfold_details(entry: dict, html: str) -> dict:
    """An Eightfold site not in settings.yaml: its company domain and which API version it uses."""
    from .site_readers import _request
    m = re.search(r'["\']?domain["\']?\s*[:=]\s*["\']([a-z0-9-]+(?:\.[a-z0-9-]+)+)["\']', html or "", re.I)
    domain = m.group(1) if m else ""
    if not domain:
        raise SearchError("This Eightfold careers site doesn't say which company it belongs to, so the agent "
                          "can't search it. Add it to settings.yaml by hand (url and domain), then search again.")
    entry = dict(entry, domain=domain)
    try:
        _request("GET", f"{entry['url']}/api/pcsx/search", params={"domain": domain, "query": "program manager"})
        entry["api"] = "pcsx"
    except Exception:  # noqa: BLE001 - the older API
        pass
    return entry


def resolve(url: str, settings: dict, company_name: str = "") -> dict:
    """Which job system to read, as {"entry": a settings.yaml-style company, "board": ..., "label": ...,
    "in_settings": bool, "html": page or ""}. Raises SearchError with a message for the person."""
    from .site_readers import _request
    url = url.strip()
    if not re.match(r"^https?://", url):
        raise SearchError("That doesn't look like a web link (it should start with https://).")
    host = _host(url)
    for domain, msg in UNSUPPORTED.items():
        if _on(host, domain):
            raise SearchError(msg)
    found, html, how = from_url(url), "", ""
    match = settings_match(settings, url, found)
    if not found and not match:
        remembered = known_site(url)
        if remembered:
            found, how = dict(remembered), "remembered"
            company_name = company_name or remembered.get("name", "")
            match = settings_match(settings, url, found) or name_match(settings, company_name)
    if not found and not match:
        refused = ""
        try:
            html = _request("GET", url, html=True)
        except RobotsDisallowed:
            refused = f"{host} asks automated readers not to read this page (robots.txt)."
        except requests.HTTPError as e:
            code = getattr(e.response, "status_code", "")
            if code not in (401, 403, 429):
                raise SearchError(f"The careers page answered {code}.")
            refused = f"{host} refuses automated readers (it answered {code}); the agent doesn't work around that."
        except requests.RequestException as e:
            raise SearchError(f"The careers page couldn't be read ({str(e)[:160]}).")
        if refused:
            # the page can't be read: the daily search, then a lookup by name, then ask for the Apply link
            match = name_match(settings, company_name) or address_match(settings, url)
            if not match:
                found, how = find_by_name(url, company_name), "by name"
            if not found and not match:
                raise NeedsLink(f"{refused} Its job board couldn't be found by name either. " + APPLY_LINK_HELP)
    if not found and not match:
        found = from_page(html, url)
        match = settings_match(settings, url, found)
        if not found and not match:
            # the company's name on the page (or as typed) is already in the daily search
            match = (name_match(settings, company_name) or name_match(settings, _page_name(html))
                     or address_match(settings, url))
        if not found and not match:
            found = greenhouse_site(html, url, company_name)
        if not found and not match:
            found = find_by_name(url, company_name, _page_name(html))
            how = "by name" if found else how
        if not found and not match:
            from .site_readers import _embedded_jobs
            jobs = None
            try:
                jobs = _embedded_jobs(html)
            except ValueError:
                pass
            if jobs is not None and all(isinstance(j, dict) and (j.get("title") or j.get("name")) for j in jobs):
                found = {"board": "careers_page", "url": url.split("?")[0].rstrip("/")}
            else:
                found = {"board": "links", "url": url}
    if match:
        entry = dict(match)
        board = entry["board"]
    else:
        entry, board = dict(found), found["board"]
        entry.pop("name", None)
        name = company_name.strip()
        if not name and board == "greenhouse":
            name = _greenhouse_name(entry["board_id"])
        if not name and html:
            name = _page_name(html)
        if not name:
            name = (entry.get("board_id") or entry.get("tenant") or host.split(".")[-2]).replace("-", " ").title()
        entry = {"name": name, **entry}
        if board == "eightfold":
            if not html:
                try:
                    html = _request("GET", url, html=True)
                except Exception:  # noqa: BLE001 - the domain may still be found below
                    html = ""
            entry = _eightfold_details(entry, html)
    return {"entry": entry, "board": board, "label": label_for(entry), "in_settings": bool(match), "html": html,
            "how": how}


def label_for(entry: dict) -> str:
    board = entry.get("board", "")
    label = BOARD_NAMES.get(board, board)
    if entry.get("board_id"):
        label += f" (board: {entry['board_id']})"
    elif board == "workday":
        label += f" ({entry['host']}, site {entry['site']})"
    return label


def from_chosen(entry: dict, settings: dict, link: str = "") -> dict:
    """The source for a job board the person confirmed after a lookup by company name (company_lookup):
    the daily search's settings for it when it's there, otherwise the entry as found."""
    match = settings_match(settings, link, entry) or name_match(settings, entry.get("name", ""))
    entry = dict(match or entry)
    return {"entry": entry, "board": entry["board"], "label": label_for(entry), "in_settings": bool(match),
            "html": "", "how": "by company name"}


# ------------------------------------------------------------------ reading

def _refusal(text: str) -> bool:
    return bool(re.search(r"\b(?:403|429)\b|Forbidden|Too Many Requests", text or ""))


def read_links(url: str, html: str, company: str, settings: dict, progress=lambda m: None) -> Tuple[List[Posting], List[str]]:
    """A careers page with no job system behind it: read its links to single postings, one at a time."""
    from .manual import NeedsPaste, _read_page
    from .site_readers import TITLE_HINT
    base_host = _host(url)
    seen, hinted, other = set(), [], []
    for href, inner in re.findall(r'<a\b[^>]*?href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', html, re.I | re.S):
        link = urljoin(url, href.strip())
        host, path = _host(link), urlsplit(link).path
        if not (host == base_host or host.endswith("." + ".".join(base_host.split(".")[-2:]))):
            continue
        if not re.search(r"/(?:jobs?|careers?|positions?|openings?|roles?|opportunities|vacancies)/[^/]+", path, re.I):
            continue
        key = link.split("#")[0].rstrip("/")
        if key in seen or key == url.rstrip("/"):
            continue
        seen.add(key)
        (hinted if TITLE_HINT.search(html_to_text(inner)) else other).append(key)
    links = (hinted or other)[:MAX_LINKS]
    notes = []
    if len(hinted or other) > MAX_LINKS:
        notes.append(f"The page links to {len(hinted or other)} postings; only the first {MAX_LINKS} were read.")
    out, unreadable = [], 0
    for i, link in enumerate(links):
        progress(f"Reading posting {i + 1} of {len(links)} from the careers page")
        time.sleep(LINK_PAUSE)                       # one request at a time, politely spaced
        try:
            out.append(_read_page(settings, link, company))
        except NeedsPaste:
            unreadable += 1
        except RobotsDisallowed:
            notes.append(f"{base_host} asks automated readers not to read its posting pages, so the agent stopped.")
            break
        except requests.HTTPError as e:
            code = getattr(e.response, "status_code", 0)
            if code in (401, 403, 429):
                notes.append(f"The site refused (answered {code}) after {i} postings, so the agent stopped. "
                             "It never works around a refusal.")
                break
            unreadable += 1
        except requests.RequestException:
            unreadable += 1
    if unreadable:
        notes.append(f"{unreadable} linked page{'s' * (unreadable != 1)} didn't publish job details the agent "
                     "can read reliably, so they were skipped.")
    if not links:
        notes.append("No links to individual postings were found on the page.")
    return out, notes


def read(source: dict, settings: dict, date_from: str, known: frozenset,
         progress=lambda m: None) -> Tuple[List[Posting], List[str]]:
    """All postings the job system lists (the readers fetch full details only for program-manager titles
    posted since date_from that aren't already in jobs.db). Returns (postings, notes)."""
    from .site_readers import SITE_READERS, run_reader
    entry, board = dict(source["entry"]), source["board"]
    if str(entry.get("paused_until") or "") > dt.date.today().isoformat():
        raise SearchError(f"{entry['name']} is paused until {entry['paused_until']} in settings.yaml (its site "
                          "refused too many requests), so it isn't searched before then.")
    if board == "links":
        return read_links(source["entry"]["url"], source["html"], entry["name"], settings, progress)
    progress(f"Reading {source['label']}")
    if board == "eightfold":
        entry.update(search_from=date_from, sweep_max_pages=EIGHTFOLD_PAGES)
        entry.setdefault("max_pages", EIGHTFOLD_PAGES if not source["in_settings"] else 15)
    try:
        if board in SITE_READERS:
            found = run_reader(entry, known, date_from)
            notes = []
            if found.error:
                if _refusal(found.error):
                    notes.append(f"The site stopped answering partway ({found.error[:160]}). The agent stopped and "
                                 f"kept the {len(found)} postings read so far; it never works around a refusal.")
                else:
                    notes.append(f"Reading stopped partway ({found.error[:160]}); the {len(found)} postings read "
                                 "so far are kept.")
                if not found:
                    raise SearchError(notes[0])
            if found.mode:
                notes.append(f"Read {found.mode}.")
            return list(found), notes
        if board in READERS:
            return READERS[board](entry), []
    except BoardNotFound as e:
        raise SearchError(f"{e}. Check the link, or the company's careers page for its current job board.")
    except RobotsDisallowed:
        raise SearchError("The site asks automated readers not to read it (robots.txt), so the agent won't.")
    except requests.HTTPError as e:
        code = getattr(e.response, "status_code", "")
        raise SearchError(f"The job board answered {code}" + (
            "; the site refuses automated readers, and the agent doesn't work around that." if code in (401, 403, 429)
            else "."))
    except requests.RequestException as e:
        raise SearchError(f"The job board couldn't be read ({str(e)[:160]}).")
    raise SearchError(f"The agent has no reader for {board}.")


# ------------------------------------------------------------------ scoring cost

def cost_per_posting() -> float:
    """The median cost of the last 200 scoring calls (data/logs/api_usage.log), or about a cent."""
    try:
        lines = (LOG_DIR / "api_usage.log").read_text(encoding="utf-8").splitlines()[-2000:]
    except OSError:
        return DEFAULT_SCORE_COST
    costs = [float(l.rsplit("$", 1)[1]) for l in lines if "\tOther\t" in l and "$" in l][-200:]
    return round(statistics.median(costs), 4) if costs else DEFAULT_SCORE_COST


# ------------------------------------------------------------------ saved searches and history

def _path(sid: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{10}", sid or ""):
        raise KeyError(sid)
    return SEARCH_DIR / f"{sid}.json"


_lock = threading.Lock()


def save(state: dict) -> None:
    SEARCH_DIR.mkdir(parents=True, exist_ok=True)
    with _lock:
        tmp = _path(state["id"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        tmp.replace(_path(state["id"]))


def load(sid: str) -> Optional[dict]:
    try:
        return json.loads(_path(sid).read_text(encoding="utf-8"))
    except (OSError, KeyError, ValueError):
        return None


def history() -> dict:
    """{"last": the last choices made, "urls": the last 10 URLs searched (newest first)}."""
    try:
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"last": {}, "urls": []}


def remember(params: dict) -> None:
    h = history()
    h["last"] = {k: params.get(k) for k in ("period", "date_from", "date_to", "staff", "senior", "pick")}
    query = params.get("query") or params["url"]
    h["urls"] = [query] + [u for u in h.get("urls", []) if u != query]
    h["urls"] = h["urls"][:10]
    DATA_DIR.mkdir(exist_ok=True)
    HISTORY_FILE.write_text(json.dumps(h, indent=1), encoding="utf-8")


# ------------------------------------------------------------------ the search

def new_state(params: dict) -> dict:
    return {"id": uuid.uuid4().hex[:10], "params": params, "status": "reading", "progress": "Starting…",
            "started": dt.datetime.now().isoformat(timespec="seconds"), "notes": [], "items": [],
            "counts": {}, "cost": 0.0, "estimate": 0.0, "source": None, "error": ""}


def _item(p: Posting, why: str, kind: str, period: Optional[bool], today: str) -> dict:
    days = None
    if p.posted:
        try:
            days = max(0, (dt.date.fromisoformat(today) - dt.date.fromisoformat(p.posted[:10])).days)
        except ValueError:
            pass
    return {"uid": p.uid, "company": p.company, "title": p.title, "location": p.location_display, "url": p.url,
            "pay_top": p.pay_top, "posted": p.posted, "date_kind": kind, "days": days, "why": why,
            "level_not_in_title": why == "Level not in title", "in_period": period,
            "score": None, "reason": "", "existing_on": None, "status": "to score"}


def run(state: dict, settings: Optional[dict] = None, confirmed_blocked: bool = False) -> dict:
    """Read, filter and (up to AUTO_SCORE_MAX postings) score. Saves the state as it goes."""
    settings = settings or load_settings()
    prm = state["params"]

    def progress(msg):
        state["progress"] = msg
        save(state)

    try:
        date_from, date_to, label = period_dates(prm["period"], prm.get("date_from", ""), prm.get("date_to", ""))
        state["period"] = {"from": date_from, "to": date_to, "label": label}
        progress("Recognizing the job system")
        if prm.get("entry"):                               # a job board confirmed after a lookup by name
            source = from_chosen(prm["entry"], settings, prm.get("url", ""))
        else:
            source = resolve(prm["url"], settings, prm.get("company", ""))
        entry = source["entry"]
        state["source"] = {k: source[k] for k in ("board", "label", "in_settings")}
        state["source"]["entry"] = {k: v for k, v in entry.items() if k not in ("search_from", "sweep_max_pages")}
        state["company"] = entry["name"]
        if (is_blocked(entry["name"]) or blocked_host(_host(prm["url"]))) and not confirmed_blocked:
            state["status"] = "blocked"
            state["error"] = (f"{entry['name']} is on your exclusion list (personal.blocked in settings.yaml). "
                              "Do you want to search it anyway?")
            save(state)
            return state
        with db.connect() as c:
            known = frozenset(r["uid"] for r in c.execute("SELECT uid FROM postings WHERE company=?", (entry["name"],)))
        if source.get("how") == "by name":
            state["notes"].append(f"{_host(prm['url'])} couldn't tell the agent its job board, so it was found by "
                                  f"looking up the name \"{entry.get('board_id')}\" on {BOARD_NAMES.get(source['board'], source['board'])}. "
                                  "If these aren't the right company's jobs, search again with the link an Apply button opens.")
        elif source.get("how") == "remembered":
            state["notes"].append(f"Used the job board you linked for {_host(prm['url'])} earlier.")
        found, notes = read(source, settings, date_from, known, progress)
        state["notes"] += notes
        if prm.get("for_page") and found:                  # the Apply link worked: remember it for that page
            remember_site(prm["for_page"], entry)
            state["notes"].append(f"Remembered: {_host(prm['for_page'])} now searches {source['label']} directly.")
        if source["board"] == "links" and not found:
            state["need_link"] = True
            state["notes"].append("No postings could be read from the careers page itself. " + APPLY_LINK_HELP)

        f, today = Filter(settings), dt.date.today().isoformat()
        kind = DATE_KINDS.get(source["board"], "posted date")
        matched, items, pending = [], [], {}
        for p in found:
            ok, why = f.search_check(p, bool(prm.get("staff")), bool(prm.get("senior")))
            if ok:
                matched.append((p, why))
        for p, why in matched:
            period = in_period(p.posted, date_from, date_to)
            if period is False:
                continue                                   # outside the period: not scored
            k = kind if p.posted_reliable else f"{kind}, approximate"
            items.append(_item(p, why, k, period, today))
            pending[p.uid] = p
        existing = {r["uid"]: r for r in db.get_postings(list(pending))}
        from .manual import normalize_url
        for it in items:
            r = existing.get(it["uid"]) or (db.posting_by_url(normalize_url, it["url"]) if it["url"] else None)
            if r is not None:
                pending.pop(it["uid"], None)
                it.update(score=r["score"], reason=r["reason"], existing_on=r["run_date"], status="already scored",
                          uid=r["uid"])
        state["items"] = items
        state["_pending"] = {u: _posting_dict(p) for u, p in pending.items()}
        state["counts"] = {"found": len(found), "matched": len(matched),
                           "in_period": sum(1 for i in items if i["in_period"]),
                           "no_date": sum(1 for i in items if i["in_period"] is None),
                           "already": sum(1 for i in items if i["status"] == "already scored"),
                           "to_score": len(pending)}
        state["unit_cost"] = cost_per_posting()
        state["estimate"] = round(len(pending) * state["unit_cost"], 2)
        state["min_score"] = int(settings.get("careers_search_min_score", 6) or 6)
        if pending and (prm.get("pick") or len(pending) > AUTO_SCORE_MAX):
            state["status"] = "needs_confirm"
            state["progress"] = ""
            save(state)
            return state
        return score(state, settings)
    except NeedsLink as e:
        state.update(status="failed", error=str(e), progress="", need_link=True)
    except SearchError as e:
        state.update(status="failed", error=str(e), progress="")
    except Exception as e:  # noqa: BLE001 - shown on the page; details in the log
        state.update(status="failed", error=f"The search failed unexpectedly ({str(e)[:200]}).", progress="")
    save(state)
    return state


def _posting_dict(p: Posting) -> dict:
    return {"company": p.company, "source_id": p.source_id, "title": p.title, "locations": p.locations,
            "url": p.url, "description": p.description, "pay_top": p.pay_top, "pay_text": p.pay_text,
            "posted": p.posted, "posted_reliable": p.posted_reliable}


def score(state: dict, settings: Optional[dict] = None, chosen: Optional[List[str]] = None) -> dict:
    """Score the postings waiting in state["_pending"] with the daily run's scorer, and save them.
    chosen: the ones ticked under "Score checked" (None = all); the rest are left unscored."""
    from . import claude_client
    from .config import resume_path
    from .resume import resume_text
    from .scorer import score_posting
    settings = settings or load_settings()
    pending = {u: Posting(**d) for u, d in (state.get("_pending") or {}).items()}
    by_uid = {i["uid"]: i for i in state["items"]}
    if chosen is not None:
        for u in [u for u in pending if u not in set(chosen)]:
            by_uid[u]["status"] = "not chosen"
            del pending[u]
    state["status"] = "scoring"
    state["progress"] = f"Scoring {len(pending)} posting{'s' * (len(pending) != 1)}"
    save(state)
    if pending:
        model, resume = settings["models"]["scoring"], resume_text(resume_path(settings))
        today, failed = dt.date.today().isoformat(), []

        def one(p: Posting):
            m = claude_client.start_meter(float("inf"))
            try:
                s = score_posting(model, resume, p)
                return p, s, m.spent, None
            except Exception as e:  # noqa: BLE001 - reported; not saved, so it can be tried again
                return p, None, m.spent, e
            finally:
                claude_client.stop_meter()

        with ThreadPoolExecutor(max_workers=4) as pool:
            for p, s, cost, err in pool.map(one, pending.values()):
                state["cost"] = round(state.get("cost", 0) + cost, 4)
                it = by_uid[p.uid]
                if err:
                    it["status"] = "scoring failed"
                    failed.append(p.title)
                    continue
                db.save_posting(p, it["why"], s["score"], s["reason"], today,
                                dt.datetime.now().isoformat(timespec="seconds"),
                                source=db.CAREERS_SEARCH, date_source=it["date_kind"])
                it.update(score=s["score"], reason=s["reason"], status="scored")
        if failed:
            state["notes"].append(f"Scoring failed for {len(failed)} posting{'s' * (len(failed) != 1)} "
                                  f"({', '.join(failed[:3])}); search again to retry them.")
    state.pop("_pending", None)
    finish(state, settings)
    return state


def finish(state: dict, settings: dict) -> None:
    cutoff = int(settings.get("careers_search_min_score", 6) or 6)
    state["min_score"] = cutoff
    shown = [i for i in state["items"] if i["score"] is not None and i["score"] >= cutoff]
    state["counts"].update(scored=sum(1 for i in state["items"] if i["status"] == "scored"),
                           not_chosen=sum(1 for i in state["items"] if i["status"] == "not chosen"),
                           shown=len(shown),
                           shown_no_date=sum(1 for i in shown if i["in_period"] is None),
                           below_cutoff=sum(1 for i in state["items"] if i["score"] is not None and i["score"] < cutoff))
    state["items"].sort(key=lambda i: i["posted"] or "", reverse=True)     # newest first within a score
    state["items"].sort(key=lambda i: -(i["score"] or 0))
    state.update(status="done", progress="")
    save(state)


def waiting_items(state: dict) -> List[dict]:
    """The postings waiting to be scored (for the "Score checked" list), newest first."""
    rows = [i for i in state.get("items", []) if i["status"] == "to score"]
    return sorted(rows, key=lambda i: i["posted"] or "", reverse=True)


def shown_items(state: dict) -> Tuple[List[dict], List[dict]]:
    """(dated postings in the period, postings with no date), both at or above the cutoff."""
    cutoff = state.get("min_score", 6)
    ok = [i for i in state.get("items", []) if i["score"] is not None and i["score"] >= cutoff]
    ok.sort(key=lambda i: i["posted"] or "", reverse=True)          # best score first, then newest
    ok.sort(key=lambda i: -i["score"])
    return [i for i in ok if i["in_period"]], [i for i in ok if i["in_period"] is None]


# ------------------------------------------------------------------ adding the company to the daily search

DAILY_KEYS = {"greenhouse": ["board_id"], "ashby": ["board_id"], "lever": ["board_id"], "workable": ["board_id"],
              "rippling": ["board_id"], "workday": ["host", "tenant", "site"], "eightfold": ["url", "domain", "api"],
              "oracle": ["host", "site"], "careers_page": ["url"]}


def daily_entry(state: dict) -> Tuple[Optional[str], str]:
    """(the settings.yaml line to add, or None, and why not)."""
    src = state.get("source") or {}
    if src.get("in_settings"):
        return None, f"{state.get('company')} is already in your daily search."
    board = src.get("board")
    if board not in DAILY_KEYS:
        return None, ("The daily search can't read this site: it has no job system the agent supports, so it was "
                      "read page by page.") if board == "links" else f"The daily search already covers {board}."
    if is_blocked(state.get("company", "")):
        return None, "This company is on your exclusion list, so it isn't added to the daily search."
    e = src["entry"]
    entry = {"name": e["name"], "board": board, **{k: e[k] for k in DAILY_KEYS[board] if e.get(k)}}
    line = yaml.safe_dump(entry, default_flow_style=True, sort_keys=False, width=1000, allow_unicode=True).strip()
    return f"  - {line}", ""


def add_to_settings(line: str, company: str, path: Path = SETTINGS_FILE) -> None:
    """Add one company line at the end of the companies list, keeping every comment. A backup of
    settings.yaml goes to data/backups/ first; if the result doesn't read back correctly it's restored."""
    text = path.read_text(encoding="utf-8")
    current = yaml.safe_load(text) or {}
    if any(str(c.get("name", "")).lower() == company.lower() for c in current.get("companies") or []):
        raise SearchError(f"{company} is already in settings.yaml.")
    lines = text.splitlines(keepends=True)
    start = next((i for i, l in enumerate(lines) if re.match(r"^companies:\s*(#.*)?$", l)), None)
    if start is None:
        raise SearchError("settings.yaml has no companies list.")
    last = start
    for i in range(start + 1, len(lines)):
        if re.match(r"^[A-Za-z_]", lines[i]):               # the next top-level setting
            break
        if lines[i].strip() and not lines[i].lstrip().startswith("#"):
            last = i
    if not lines[last].endswith("\n"):
        lines[last] += "\n"
    added = [f"  # Added from \"Search a careers page\" on {dt.date.today().isoformat()}\n", line.rstrip() + "\n"]
    backup = DATA_DIR / "backups" / f"settings_{dt.datetime.now():%Y%m%d_%H%M%S}.yaml"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text(text, encoding="utf-8")
    path.write_text("".join(lines[:last + 1] + added + lines[last + 1:]), encoding="utf-8")
    try:
        names = [c.get("name") for c in (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("companies") or []]
        ok = company in names
    except yaml.YAMLError:
        ok = False
    if not ok:
        path.write_text(text, encoding="utf-8")
        raise SearchError("The entry couldn't be added cleanly, so settings.yaml was left unchanged.")
