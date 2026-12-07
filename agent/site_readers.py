"""Readers for companies that run their own career sites (big tech) or use
job systems other than Greenhouse / Lever / Ashby.

These read the same job data each company's official careers page loads in
your browser. They are not documented public feeds, so a company can change
them without notice - if a reader breaks, the daily run says so and the other
companies keep working. Every request first checks the site's robots.txt.

To save work, readers that need one extra request per posting (for the full
description) only make it for postings that (a) look like program-manager
roles, (b) haven't been seen before and (c) aren't older than the first-check
window.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
import time
from typing import Callable, Dict, Iterable, List, Optional

import requests

from .fetchers import HEADERS, TIMEOUT, Posting, html_to_text, iso_date, top_of_pay_range
from . import http
from .robots import check as robots_check

QUERIES = ["technical program manager", "engineering program manager", "program management"]
WORKDAY_QUERIES = ["program manager"]     # Workday search is loose; this catches TPM, EPM and variants
# A title must look like this before we spend a request on its details.
# (Broader than the real role filter in settings.yaml, so nothing is missed.)
TITLE_HINT = re.compile(r"program manag|\bTPM\b|\bEPM\b", re.I)
PAUSE = 0.5          # seconds between detail requests, to be polite


_local = threading.local()        # per-company pause (companies are read in parallel)

MAX_DAILY_PAGES = 15        # newest-first read: if it hasn't reached known jobs by then, a full sweep is due
SWEEP_WEEKDAY = 6           # Sunday: weekly full sweep (safety net for the newest-first stop rule)
SWEEP_EVERY_DAYS = 8        # ...or whenever the last full sweep is older than this (e.g. a missed Sunday)
COVERED_MARGIN_DAYS = 3     # newest-first: jobs posted this long before the last complete read count as covered


class ReadResult(list):
    """The postings a reader returned, plus what happened. A plain list for callers that don't care.
    error: why reading stopped early ("" if it finished). stopped_at: where (query and page).
    search_ids: every job ID the search pages returned (any title). state: the company's reader
    state to save (Eightfold), or None."""
    def __init__(self, items=(), error="", stopped_at="", search_ids=(), state=None, mode=""):
        super().__init__(items)
        self.error, self.stopped_at, self.mode = error, stopped_at, mode
        self.search_ids, self.state = set(search_ids), state

    @property
    def partial(self) -> bool:
        return bool(self.error)


def _collected() -> Dict[str, Posting]:
    """The postings dict a reader fills; run_reader keeps it if the reader stops partway."""
    if getattr(_local, "collected", None) is None:
        _local.collected = {}
    return _local.collected


def _note(**kw) -> None:
    """Readers record progress here (where they are, job IDs seen, state to save)."""
    if getattr(_local, "report", None) is None:
        _local.report = {}
    _local.report.update(kw)


_filter_cache = {}


def _the_filter():
    """The same Filter the daily run uses (settings.yaml), built once."""
    if "f" not in _filter_cache:
        from .config import load_settings
        from .filters import Filter
        _filter_cache["f"] = Filter(load_settings())
    return _filter_cache["f"]


UNCLEAR_LOCATION = re.compile(r"multiple|remote|various|anywhere|location", re.I)


def location_unclear(locations) -> bool:
    """Missing, shortened (no comma, e.g. "Redmond" or "2 Locations"), "Multiple locations" or
    remote: the search result doesn't tell us enough, so the details must be read."""
    locs = [l for l in (locations or []) if (l or "").strip()]
    return not locs or any(UNCLEAR_LOCATION.search(l) or "," not in l for l in locs)


def passes_precheck(title: str, locations, f=None) -> bool:
    """Before asking for a job's details: would the full filter keep it? Uses the filter's own title,
    excluded-word and location rules. The pay/seniority rule needs the description, so it isn't
    applied here, and an unclear location always passes. So this never drops a job the full
    filter would keep."""
    f = f or _the_filter()
    if not f.title_re.search(title or "") or f.exclude_re.search(title or ""):
        return False
    return location_unclear(locations) or f.any_location_ok(list(locations or []))


def _request(method: str, url: str, *, params=None, json_body=None, html=False):
    time.sleep(getattr(_local, "pause", PAUSE))     # never hit a site in rapid bursts
    prepared = requests.Request(method, url, params=params).prepare()
    robots_check(prepared.url)
    headers = dict(HEADERS)
    if html:
        headers["Accept"] = "text/html"
    # paced, limited and retried (dropped connections, timeouts, 429/5xx): see agent/http.py
    r = http.fetch(method, url, params=params, json_body=json_body, headers=headers)
    r.raise_for_status()
    return r.text if html else r.json()


def _want_details(title: str, uid: str, posted: Optional[str], known, older_than) -> bool:
    if not TITLE_HINT.search(title or "") or uid in known:
        return False
    return not (older_than and posted and posted < older_than)


def _strings(obj, min_len: int = 40) -> Iterable[str]:
    """All longer text values inside nested JSON (used to collect descriptions)."""
    if isinstance(obj, str):
        if len(obj) >= min_len:
            yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v, min_len)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v, min_len)


def _epoch_date(ts) -> Optional[str]:
    try:
        return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


# ------------------------------------------------------------------ Workday
# settings: board: workday, host: nvidia.wd5.myworkdayjobs.com, tenant: nvidia, site: NVIDIAExternalCareerSite

def _workday_list_date(text: str) -> Optional[str]:
    """'Posted Today' / 'Posted Yesterday' / 'Posted 5 Days Ago' / 'Posted 30+ Days Ago' -> rough date."""
    t = (text or "").lower()
    today = dt.date.today()
    if "today" in t:
        return today.isoformat()
    if "yesterday" in t:
        return (today - dt.timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\+?\s*days", t)
    return (today - dt.timedelta(days=int(m.group(1)))).isoformat() if m else None


def fetch_workday(company: dict, known=frozenset(), older_than=None) -> List[Posting]:
    host, tenant, site = company["host"], company["tenant"], company["site"]
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    out: Dict[str, Posting] = _collected()
    for query in WORKDAY_QUERIES:
        empty_pages, total = 0, 0
        for page in range(25):                         # at most 500 results per search
            data = _request("POST", f"{base}/jobs", json_body={
                "appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": query})
            items = data.get("jobPostings") or []
            if not items:
                break
            hits = 0
            for j in items:
                title = (j.get("title") or "").strip()
                if not TITLE_HINT.search(title):
                    continue
                hits += 1
                sid = (j.get("bulletFields") or [None])[0] or j.get("externalPath", "")
                uid = f"{company['name']}|{sid}"
                if uid in out:
                    continue
                rough = _workday_list_date(j.get("postedOn", ""))
                p = Posting(company=company["name"], source_id=sid, title=title,
                            locations=[j.get("locationsText", "")],
                            url=f"https://{host}/{site}{j.get('externalPath', '')}", description="",
                            posted=rough, posted_reliable=False)
                if _want_details(title, uid, rough, known, older_than):
                    info = (_request("GET", f"{base}{j['externalPath']}").get("jobPostingInfo") or {})
                    desc = html_to_text(info.get("jobDescription", ""))
                    locs = [info.get("location", "")] + list(info.get("additionalLocations") or [])
                    p.locations = [re.sub(r"^([A-Z]{2})-([A-Z]{2})-", r"\1, \2, ", l) for l in locs if l]
                    p.description, p.pay_top = desc, top_of_pay_range(desc)
                    exact = iso_date(info.get("startDate"))
                    p.posted, p.posted_reliable = (exact, True) if exact else (rough, False)
                    p.url = info.get("externalUrl") or p.url
                out[uid] = p
            empty_pages = 0 if hits else empty_pages + 1
            total = total or int(data.get("total") or 0)     # Workday sends the total on page 1 only
            if empty_pages >= 3 or (page + 1) * 20 >= total:
                break
    return list(out.values())


# ------------------------------------------------------------------ Eightfold
# settings: board: eightfold, url: https://explore.jobs.netflix.net, domain: netflix.com, api: v2 | pcsx

def _sweep_needed(state: dict, today: dt.date) -> bool:
    if state.get("sweep_due") or state.get("resume_query") is not None or not state.get("last_sweep"):
        return True
    last = dt.date.fromisoformat(state["last_sweep"])
    return (today.weekday() == SWEEP_WEEKDAY and (today - last).days >= 3) or (today - last).days >= SWEEP_EVERY_DAYS


def fetch_eightfold(company: dict, known=frozenset(), older_than=None) -> List[Posting]:
    """Eightfold career sites (Microsoft, Netflix, PayPal, Qualcomm, NetApp).

    Optional settings (pcsx sites only; tested on Microsoft):
      location: "United States"  - the site filters the search to that place (fewer pages)
      newest_first: true         - daily read sorted newest first, stopping at jobs already looked at;
                                   a full sweep runs weekly (Sunday), after a partial read, and until a
                                   first sweep has completed. A full sweep that stops partway resumes
                                   from that query and page on the next run.
      full_sweep: false          - for a site that allows very few requests: never run full sweeps, only
                                   the newest-first read (jobs older than the last complete read, or than
                                   a week on the first read, count as already covered)
      max_pages: 5               - at most this many pages in the newest-first read (default 15)
    Set by "Search a careers page" (never in settings.yaml):
      search_from: "YYYY-MM-DD"  - newest first back to this date, ignoring the daily run's markers
      sweep_max_pages: 5         - page cap for sites that can't sort newest first
    """
    from . import db
    base, domain = company["url"].rstrip("/"), company["domain"]
    pcsx = company.get("api") == "pcsx"
    out = _collected()
    today = dt.date.today()
    search_from = company.get("search_from")
    newest_first = bool(pcsx and (company.get("newest_first") or search_from))
    state = db.reader_state(company["name"]) if newest_first and not search_from else {}
    found_ids: set = set()
    _note(search_ids=found_ids)

    def search(query: str, page: int, newest: bool):
        if pcsx:
            params = {"domain": domain, "query": query, "start": page * 10}
            if company.get("location"):
                params["location"] = company["location"]
            if newest:
                params["sort_by"] = "timestamp"
            data = _request("GET", f"{base}/api/pcsx/search", params=params).get("data") or {}
        else:
            data = _request("GET", f"{base}/api/apply/v2/jobs",
                            params={"domain": domain, "query": query, "start": page * 10, "num": 10})
        items = data.get("positions") or []
        found_ids.update(str(j.get("id")) for j in items)
        return items, int(data.get("count") or 0)

    def take(j) -> bool:
        """Add one search result; True if its title looks like a program-manager role."""
        title = (j.get("name") or "").strip()
        if not TITLE_HINT.search(title):
            return False
        sid = str(j.get("id"))
        uid = f"{company['name']}|{sid}"
        if uid in out:
            return True
        if pcsx:
            posted, reliable = _epoch_date(j.get("postedTs")), bool(j.get("postedTs"))
        else:   # v2 has only created/updated times; the later one is the closer stand-in
            posted, reliable = _epoch_date(max(j.get("t_create") or 0, j.get("t_update") or 0) or None), False
        url = j.get("canonicalPositionUrl") or (base + j.get("positionUrl", f"/careers/job/{sid}"))
        p = Posting(company=company["name"], source_id=sid, title=title,
                    locations=list(j.get("locations") or [j.get("location", "")]), url=url,
                    description="", posted=posted, posted_reliable=reliable)
        # details only for jobs the full filter could keep (it then rejects the rest by title/location)
        if _want_details(title, uid, posted, known, older_than) and passes_precheck(title, p.locations):
            if pcsx:
                d = _request("GET", f"{base}/api/pcsx/position_details",
                             params={"position_id": sid, "domain": domain, "hl": "en"}).get("data") or {}
                desc = html_to_text(d.get("jobDescription", ""))
                p.url = d.get("publicUrl") or p.url
            else:
                d = _request("GET", f"{base}/api/apply/v2/jobs/{sid}", params={"domain": domain})
                desc = html_to_text(d.get("job_description", ""))
                # The real posting date is on the job's own page ("datePosted")
                job_page = _request("GET", url, html=True)
                m = re.search(r'"datePosted"\s*:\s*"([^"]+)"', job_page)
                if m and iso_date(m.group(1)):
                    p.posted, p.posted_reliable = iso_date(m.group(1)), True
            p.description, p.pay_top = desc, top_of_pay_range(desc)
            p.locations = list(d.get("locations") or p.locations)
        out[uid] = p
        return True

    allow_sweep = company.get("full_sweep", True) is not False and not search_from
    if newest_first and (not allow_sweep or not _sweep_needed(state, today)):
        # ---- daily read: newest first, one query, stop at the first page of jobs already covered
        seen = set() if search_from else db.search_ids(company["name"])
        last = state.get("last_complete") or state.get("last_sweep")
        if search_from:
            covered_before = dt.date.fromisoformat(search_from)
        elif last:
            covered_before = dt.date.fromisoformat(last) - dt.timedelta(days=COVERED_MARGIN_DAYS)
        else:   # never read completely: without sweeps, a week back is the limit
            covered_before = None if allow_sweep else today - dt.timedelta(days=7)
        query = company.get("daily_query", "program manager")
        # until this read finishes, a partial read means "sweep next" (if sweeps are allowed)
        new_state = dict(state, sweep_due=allow_sweep)
        if not allow_sweep:
            new_state.update(resume_query=None, resume_page=None)
        _note(mode="newest first", state=new_state)
        for page in range(int(company.get("max_pages") or MAX_DAILY_PAGES)):
            _note(stopped_at=f'newest-first read, query "{query}", page {page + 1}')
            items, _ = search(query, page, newest=True)
            if not items:
                break
            for j in items:
                take(j)
            def covered(j) -> bool:
                posted = _epoch_date(j.get("postedTs"))
                return str(j.get("id")) in seen or bool(covered_before and posted and posted < covered_before.isoformat())
            if all(covered(j) for j in items):
                break
        else:
            if allow_sweep:
                return list(out.values())             # never reached known jobs: sweep_due stays set
            _note(mode="newest first (stopped at the page limit)")
        new_state.update(sweep_due=False, last_complete=today.isoformat())
        return list(out.values())

    # ---- full sweep (and every non-newest-first site): all queries, relevance order
    start_q = state.get("resume_query") or 0
    start_page = state.get("resume_page") or 0
    new_state = dict(state)
    _note(mode="full sweep" if newest_first else "", state=new_state if newest_first else None)
    for qi in range(start_q, len(QUERIES)):
        query = QUERIES[qi]
        empty_pages, total = 0, 0
        for page in range(start_page if qi == start_q else 0, int(company.get("sweep_max_pages") or 40)):
            new_state.update(resume_query=qi, resume_page=page, sweep_due=True)
            _note(stopped_at=f'query "{query}", page {page + 1}')
            items, count = search(query, page, newest=False)
            if not items:
                break
            hits = sum(take(j) for j in items)
            empty_pages = 0 if hits else empty_pages + 1
            total = total or count
            if empty_pages >= 3 or (total and (page + 1) * 10 >= total):
                break
    new_state.update(resume_query=None, resume_page=None, sweep_due=False,
                     last_sweep=today.isoformat(), last_complete=today.isoformat())
    return list(out.values())


# ------------------------------------------------------------------ Oracle Cloud
# settings: board: oracle, host: https://eeho.fa.us2.oraclecloud.com, site: CX_45001

def fetch_oracle(company: dict, known=frozenset(), older_than=None) -> List[Posting]:
    host, site = company["host"].rstrip("/"), company["site"]
    api = f"{host}/hcmRestApi/resources/latest"
    out: Dict[str, Posting] = _collected()
    for query in QUERIES:
        for page in range(12):
            finder = (f"findReqs;siteNumber={site},keyword={query},limit=25,offset={page * 25},"
                      f"sortBy=POSTING_DATES_DESC")
            data = _request("GET", f"{api}/recruitingCEJobRequisitions",
                            params={"onlyData": "true", "expand": "requisitionList.secondaryLocations",
                                    "finder": finder})
            reqs = ((data.get("items") or [{}])[0].get("requisitionList")) or []
            if not reqs:
                break
            for j in reqs:
                title = (j.get("Title") or "").strip()
                if not TITLE_HINT.search(title):
                    continue
                sid = str(j.get("Id"))
                uid = f"{company['name']}|{sid}"
                if uid in out:
                    continue
                posted = iso_date(j.get("PostedDate"))
                locs = [j.get("PrimaryLocation", "")] + [l.get("Name", "") for l in j.get("secondaryLocations") or []]
                p = Posting(company=company["name"], source_id=sid, title=title, locations=[l for l in locs if l],
                            url=f"{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{sid}", description="",
                            posted=posted)
                if _want_details(title, uid, posted, known, older_than):
                    d = _request("GET", f"{api}/recruitingCEJobRequisitionDetails",
                                 params={"expand": "all", "onlyData": "true",
                                         "finder": f'ById;Id="{sid}",siteNumber={site}'})
                    it = (d.get("items") or [{}])[0]
                    desc = "\n\n".join(html_to_text(it.get(k) or "") for k in
                                       ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                        "ExternalQualificationsStr", "CorporateDescriptionStr"))
                    p.description, p.pay_top = desc.strip(), top_of_pay_range(desc)
                out[uid] = p
            # newest first: once a whole page is older than the window, stop
            dates = [iso_date(j.get("PostedDate")) for j in reqs]
            if older_than and all(d and d < older_than for d in dates):
                break
    return list(out.values())


# ------------------------------------------------------------------ Atlassian
# settings: board: atlassian   (Atlassian only publishes an "updated" date, used as the posting date)

def fetch_atlassian(company: dict, known=frozenset(), older_than=None) -> List[Posting]:
    data = _request("GET", "https://www.atlassian.com/endpoint/careers/listings")
    out = []
    for j in data:
        updated = (j.get("portalJobPost") or {}).get("updatedDate", "")
        try:
            posted = dt.datetime.strptime(updated, "%Y-%m-%d %I:%M %p").date().isoformat()
        except ValueError:
            posted = iso_date(updated)
        desc = "\n\n".join(html_to_text(t) for k, t in j.items()
                           if isinstance(t, str) and k not in ("title", "category") and "<" in t)
        out.append(Posting(company=company["name"], source_id=str(j.get("id")), title=(j.get("title") or "").strip(),
                           locations=[re.sub(r"\s+", " ", l) for l in j.get("locations") or []],
                           url=f"https://www.atlassian.com/company/careers/details/{j.get('id')}",
                           description=desc, pay_top=top_of_pay_range(desc), posted=posted,
                           posted_reliable=False))      # "updated" date only
    return out


# ------------------------------------------------------------------ Workable
# settings: board: workable, board_id: huggingface

def fetch_workable(company: dict, known=frozenset(), older_than=None) -> List[Posting]:
    data = _request("GET", f"https://apply.workable.com/api/v1/widget/accounts/{company['board_id']}",
                    params={"details": "true"})
    out = []
    for j in data.get("jobs") or []:
        locs = [", ".join(x for x in (l.get("city"), l.get("region"), l.get("country")) if x)
                for l in j.get("locations") or []]
        if not locs:
            locs = [", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)]
        if j.get("telecommuting") and any("United States" in l for l in locs):
            locs.append("Remote - US")
        desc = html_to_text(j.get("description", ""))
        out.append(Posting(company=company["name"], source_id=j.get("shortcode", ""), title=(j.get("title") or "").strip(),
                           locations=[l for l in locs if l], url=j.get("url", ""), description=desc,
                           pay_top=top_of_pay_range(desc), posted=iso_date(j.get("published_on"))))
    return out


# ------------------------------------------------------------------ Rippling
# settings: board: rippling, board_id: rippling

def fetch_rippling(company: dict, known=frozenset(), older_than=None) -> List[Posting]:
    base = f"https://api.rippling.com/platform/api/ats/v1/board/{company['board_id']}/jobs"
    out = []
    for j in _request("GET", base):
        title = (j.get("name") or "").strip()
        sid = j.get("uuid", "")
        uid = f"{company['name']}|{sid}"
        loc = (j.get("workLocation") or {}).get("label", "")
        p = Posting(company=company["name"], source_id=sid, title=title, locations=[loc] if loc else [],
                    url=j.get("url", ""), description="")
        if _want_details(title, uid, None, known, None):       # the list has no dates
            d = _request("GET", f"{base}/{sid}")
            desc = "\n\n".join(html_to_text(t) for t in _strings(d.get("description") or {}))
            p.description, p.pay_top = desc, top_of_pay_range(desc)
            p.posted, p.posted_reliable = iso_date(d.get("createdOn")), False   # created, not published
            p.locations = list(d.get("workLocations") or p.locations)
            for rng in d.get("payRangeDetails") or []:
                top = rng.get("rangeEnd") or rng.get("max")
                if isinstance(top, (int, float)) and top > 20000:
                    p.pay_top = max(p.pay_top or 0, float(top))
        out.append(p)
    return out


# ------------------------------------------------------------------ Apple
# settings: board: apple   (jobs.apple.com; reads the data the search page itself carries)

def _apple_data(html: str) -> dict:
    m = re.search(r"window\.__staticRouterHydrationData\s*=\s*JSON\.parse\((\".*?\")\);", html, re.S)
    if not m:
        raise ValueError("jobs.apple.com page format changed - the Apple reader needs an update")
    return json.loads(json.loads(m.group(1))).get("loaderData") or {}


def _apple_location(loc: dict) -> str:
    name = loc.get("name") or loc.get("city") or ""
    inner = re.search(r"\(([^)]+)\)", name)           # "Santa Clara Valley (Cupertino)" -> "Cupertino"
    name = inner.group(1) if inner else name
    country = loc.get("countryName") or ""
    state = loc.get("stateProvince") or ""
    return ", ".join(x for x in (name, state, country) if x)


# jobs.apple.com treats plain words loosely ("engineering program manager" matches 4,500 jobs, so 15 pages
# reached back only a few days); a quoted phrase matches the title words exactly.
APPLE_QUERIES = ['"program manager"', '"program management"']


def fetch_apple(company: dict, known=frozenset(), older_than=None) -> List[Posting]:
    out: Dict[str, Posting] = _collected()
    for query in APPLE_QUERIES:
        for page in range(1, 16):                       # newest first, 20 per page
            loader = _apple_data(_request("GET", "https://jobs.apple.com/en-us/search", html=True, params={
                "search": query, "sort": "newest", "location": "united-states-USA", "page": page}))
            items = (loader.get("search") or {}).get("searchResults") or []
            if not items:
                break
            all_old_or_known = True
            for j in items:
                sid = str(j.get("positionId") or j.get("id"))
                uid = f"{company['name']}|{sid}"
                posted = iso_date(j.get("postDateInGMT"))
                if uid not in known and not (older_than and posted and posted < older_than):
                    all_old_or_known = False
                title = (j.get("postingTitle") or "").strip()
                if not TITLE_HINT.search(title) or uid in out:
                    continue
                url = f"https://jobs.apple.com/en-us/details/{sid}/{j.get('transformedPostingTitle', '')}"
                p = Posting(company=company["name"], source_id=sid, title=title,
                            locations=[_apple_location(l) for l in j.get("locations") or []],
                            url=url, description=j.get("jobSummary") or "", posted=posted)
                if _want_details(title, uid, posted, known, older_than):
                    detail = _apple_data(_request("GET", url, html=True)).get("jobDetails") or {}
                    desc = "\n\n".join(html_to_text(t) for t in _strings(detail.get("jobsData") or {}))
                    p.description = desc or p.description
                    p.pay_top = top_of_pay_range(desc)
                out[uid] = p
            if all_old_or_known:                         # everything newer was already handled
                break
    return list(out.values())


# ------------------------------------------------------------------ Google
# settings: board: google, locations: [...]
# Google's robots.txt allows the first page of results but not later pages, so
# the reader looks at the 20 newest matches for each search and each location.

def _google_jobs(html: str) -> list:
    m = re.search(r"AF_initDataCallback\(\{key: 'ds:1'.*?data:(.*?), sideChannel: \{\}\}\);</script>", html, re.S)
    if not m:
        raise ValueError("Google careers page format changed - the Google reader needs an update")
    data = json.loads(m.group(1))
    return data[0] or []


def fetch_google(company: dict, known=frozenset(), older_than=None) -> List[Posting]:
    """Optional settings:
      only_company: DeepMind          -> search only that Alphabet company's jobs on Google's site
      skip_companies: [DeepMind]      -> leave out jobs listed under its own company entry
    """
    out: Dict[str, Posting] = _collected()
    only = company.get("only_company")
    skip = {c.lower() for c in company.get("skip_companies") or []}
    for query in QUERIES:
        for location in company.get("locations") or ["Mountain View, CA, USA"]:
            params = {"q": f'"{query}"', "location": location, "sort_by": "date"}
            if only:
                params["company"] = only
            jobs = _google_jobs(_request("GET", "https://www.google.com/about/careers/applications/jobs/results",
                                         html=True, params=params))
            for j in jobs:
                listed_under = google_listed_under(j)
                if listed_under.lower() in skip or (only and listed_under.lower() != only.lower()):
                    continue
                p = google_posting(company["name"], j)
                out[p.source_id] = p
    return list(out.values())


def google_listed_under(j: list) -> str:
    """The Alphabet company a Google careers job is listed under (Google, DeepMind, Wing...)."""
    return str(j[7] if len(j) > 7 and j[7] else "")


def google_posting(name: str, j: list) -> Posting:
    """One job in Google careers' page data (search results or a job's own page)."""
    def part(i):
        try:
            v = j[i]
            return v[1] if isinstance(v, list) and len(v) > 1 and isinstance(v[1], str) else ""
        except IndexError:
            return ""
    sid = str(j[0])
    desc = "\n\n".join(html_to_text(part(i)) for i in (10, 3, 4, 19) if part(i))
    locs = [l[0] for l in (j[9] or []) if l and l[0]] if len(j) > 9 else []
    posted = _epoch_date((j[12] or [None])[0]) if len(j) > 12 and j[12] else None
    return Posting(company=name, source_id=sid, title=(j[1] or "").strip(), locations=locs,
                   url=f"https://www.google.com/about/careers/applications/jobs/results/{sid}",
                   description=desc, pay_top=top_of_pay_range(desc), posted=posted,
                   posted_reliable=False)   # Google doesn't label or show this date


# ------------------------------------------------------------------ careers page (Next.js)
# settings: board: careers_page, url: https://cursor.com/careers
# For a company with no public job feed whose careers page carries its job list in the page data
# ("jobs":[...]), as cursor.com/careers does. The list's format isn't documented, so if a job has
# no readable title the reader stops with a clear message instead of guessing.

def _embedded_jobs(page: str) -> Optional[list]:
    """The "jobs":[...] list in a Next.js page's data, or None if the page has none."""
    text = page.replace('\\"', '"')                    # the page data is an escaped JSON string
    start = text.find('"jobs":[')
    if start < 0:
        return None
    i = start + len('"jobs":')
    depth, in_str, esc = 0, False, False
    for j in range(i, len(text)):
        ch = text[j]
        if in_str:
            esc = (ch == "\\") and not esc
            if ch == '"' and not esc:
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth == 0:
                return json.loads(text[i:j + 1])
    return None


def _first(d: dict, *keys) -> str:
    for k in keys:
        v = d.get(k)
        if isinstance(v, dict):
            v = v.get("name") or v.get("title")
        if isinstance(v, list):
            v = ", ".join(str(x.get("name") if isinstance(x, dict) else x) for x in v)
        if v:
            return str(v).strip()
    return ""


def fetch_careers_page(company: dict, known=frozenset(), older_than=None) -> List[Posting]:
    base = company["url"].rstrip("/")
    jobs = _embedded_jobs(_request("GET", base, html=True))
    if jobs is None:
        raise ValueError(f"{company['name']}'s careers page changed: no job list found at {base}")
    out = []
    for j in jobs:
        title = _first(j, "title", "name", "jobTitle") if isinstance(j, dict) else ""
        if not title:
            raise ValueError(f"{company['name']}'s careers page lists {len(jobs)} jobs in a format this "
                             f"reader doesn't know yet ({base}); the reader needs updating")
        link = _first(j, "url", "jobUrl", "applyUrl", "href", "absolute_url") or _first(j, "slug", "id")
        if link and not link.startswith("http"):
            link = f"{base}/{link.lstrip('/')}"
        uid = _first(j, "id", "slug") or link or title
        desc = _first(j, "description", "descriptionPlain", "content")
        if not desc and link.startswith("http") and _want_details(title, f"{company['name']}|{uid}", None, known, older_than):
            desc = html_to_text(_request("GET", link, html=True))
        out.append(Posting(company=company["name"], source_id=uid, title=title,
                           locations=[l for l in [_first(j, "location", "locations", "locationName", "office")] if l],
                           url=link or base, description=html_to_text(desc) if "<" in desc else desc,
                           pay_top=top_of_pay_range(desc), posted=iso_date(_first(j, "publishedAt", "postedAt", "createdAt") or None)))
    return out


SITE_READERS: Dict[str, Callable] = {
    "careers_page": fetch_careers_page,
    "workday": fetch_workday,
    "eightfold": fetch_eightfold,
    "oracle": fetch_oracle,
    "atlassian": fetch_atlassian,
    "workable": fetch_workable,
    "rippling": fetch_rippling,
    "apple": fetch_apple,
    "google": fetch_google,
}


def run_reader(company: dict, known=frozenset(), older_than=None) -> ReadResult:
    """Entry point used by fetchers.fetch_company. settings may set 'pause' (seconds
    between requests) for sites that are strict about request speed.

    If the reader stops partway (a refusal, a network error, an unexpected answer), the postings
    read so far are returned with .error set, so the daily run keeps and scores them."""
    _local.pause = float(company.get("pause", PAUSE))
    _local.collected = {}
    _local.report = {}
    try:
        found = SITE_READERS[company["board"]](company, known, older_than)
        error = ""
    except Exception as e:  # noqa: BLE001 - reported as "partial" (or as a failure if nothing was read)
        found, error = list(_local.collected.values()), str(e)
    rep = _local.report
    return ReadResult(found, error=error, stopped_at=rep.get("stopped_at", "") if error else "",
                      search_ids=rep.get("search_ids") or (), state=rep.get("state"), mode=rep.get("mode", ""))
