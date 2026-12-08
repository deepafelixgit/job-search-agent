"""A small local database (data/jobs.db) that remembers what the agent has seen.

Tables:
  postings  - full details of every posting that passed the filters and was
              scored (shown in the web app if its score is high enough)
  seen_ids  - only the ID of postings that did NOT pass the filters, or were
              older than the first-check window, so they're skipped next time.
              kind = 'filtered' (failed a rule) or 'old' (posted too long ago)
  companies_checked - companies the agent has already read at least once
  held_postings - new postings held for review instead of scored, because a company suddenly had
              many more than usual in one run (max_new_per_company); they wait for the user's choice
  runs      - one row per run (date, counts, status message)
  search_ids - every job ID a search page returned (any title), so newest-first readers can
              stop paging once they reach jobs already looked at
  reader_state - per company: full-sweep progress (where to resume), whether a sweep is due,
              and the dates of the last full sweep and the last complete read
  missing_boards - companies whose job board answered "not found" (404): which board entry,
              when it was first missing and last checked, so later runs don't keep asking
  pending_sheet_rows - spreadsheet rows waiting because Excel had the file open
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator, List, Optional

from .config import DB_FILE, DATA_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS postings (
    uid TEXT PRIMARY KEY,
    company TEXT, title TEXT, location TEXT, url TEXT,
    description TEXT, pay_top REAL, why_kept TEXT,
    score INTEGER, reason TEXT,
    run_date TEXT, first_seen TEXT
);
CREATE INDEX IF NOT EXISTS idx_postings_date ON postings(run_date);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date TEXT, started_at TEXT, finished_at TEXT,
    trigger TEXT, status TEXT, fetched INTEGER, matched INTEGER, new INTEGER, message TEXT
);
CREATE TABLE IF NOT EXISTS pending_sheet_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT, company TEXT, role TEXT
);
CREATE TABLE IF NOT EXISTS seen_ids (
    uid TEXT PRIMARY KEY, kind TEXT, first_seen TEXT
);
CREATE TABLE IF NOT EXISTS companies_checked (
    company TEXT PRIMARY KEY, first_checked TEXT
);
CREATE TABLE IF NOT EXISTS run_failures (
    run_id INTEGER, company TEXT, error TEXT, retried_by INTEGER
);
CREATE TABLE IF NOT EXISTS search_ids (
    uid TEXT PRIMARY KEY, first_seen TEXT
);
CREATE TABLE IF NOT EXISTS held_postings (
    uid TEXT PRIMARY KEY, company TEXT, why TEXT, data TEXT, held_on TEXT
);
CREATE TABLE IF NOT EXISTS missing_boards (
    company TEXT PRIMARY KEY, board TEXT, since TEXT, last_checked TEXT
);
CREATE TABLE IF NOT EXISTS reader_state (
    company TEXT PRIMARY KEY, sweep_due INTEGER, resume_query INTEGER, resume_page INTEGER,
    last_sweep TEXT, last_complete TEXT
);
"""

# Columns added after the first version; older databases get them automatically.
NEW_COLUMNS = [("postings", "posted", "TEXT"), ("pending_sheet_rows", "url", "TEXT"),
               ("postings", "source", "TEXT"),
               ("pending_sheet_rows", "score", "INTEGER"), ("pending_sheet_rows", "days", "INTEGER"),
               ("run_failures", "kind", "TEXT"),
               ("postings", "date_source", "TEXT"),
               ("companies_checked", "last_read", "TEXT")]
# postings.source: "manual" (added with "Score a posting"), "careers page search", or empty (daily run)
# postings.date_source: which date "posted" is (careers page search), e.g. "first published date"
# run_failures.kind: "failed" (nothing read), "partial" or "not_found"
# companies_checked.last_read: the last daily run that read the company completely


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    DATA_DIR.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        for table, col, kind in NEW_COLUMNS:
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
        yield conn
        conn.commit()
    finally:
        conn.close()


def seen_uids() -> set:
    """Every posting ID the agent has already dealt with (scored, filtered out, or too old)."""
    with connect() as c:
        return ({r["uid"] for r in c.execute("SELECT uid FROM postings")} |
                {r["uid"] for r in c.execute("SELECT uid FROM seen_ids")} |
                {r["uid"] for r in c.execute("SELECT uid FROM held_postings")})


CAREERS_SEARCH = "careers page search"       # source of postings found with "Search a careers page"


def save_posting(p, why_kept: str, score: int, reason: str, run_date: str, now: str,
                 source: Optional[str] = None, date_source: Optional[str] = None) -> None:
    with connect() as c:
        c.execute(
            "INSERT OR IGNORE INTO postings (uid, company, title, location, url, description, pay_top, "
            "why_kept, score, reason, run_date, first_seen, posted, source, date_source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p.uid, p.company, p.title, p.location_display, p.url, p.description,
             p.pay_top, why_kept, score, reason, run_date, now,
             p.posted if p.posted_reliable else None,      # None -> shown as "Unknown"
             source, date_source),
        )


def save_manual_posting(p, score: int, reason: str, run_date: str, now: str) -> None:
    """A posting added with "Score a posting" (filters not applied; labeled "Added manually")."""
    with connect() as c:
        c.execute(
            "INSERT OR REPLACE INTO postings (uid, company, title, location, url, description, pay_top, "
            "why_kept, score, reason, run_date, first_seen, posted, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p.uid, p.company, p.title, p.location_display, p.url, p.description, p.pay_top,
             "added manually", score, reason, run_date, now, p.posted if p.posted_reliable else None, "manual"))


def update_score(uid: str, score: int, reason: str) -> None:
    """Rescore: new score and reason; the posting stays on its original date."""
    with connect() as c:
        c.execute("UPDATE postings SET score=?, reason=? WHERE uid=?", (score, reason, uid))


def posting_by_url(normalize, url: str) -> Optional[sqlite3.Row]:
    """The saved posting whose link is the same as `url` (compared with normalize())."""
    want = normalize(url)
    with connect() as c:
        for r in c.execute("SELECT * FROM postings WHERE url IS NOT NULL AND url != ''"):
            if normalize(r["url"]) == want:
                return r
    return None


def remember_ids(uids: List[str], kind: str, run_date: str) -> None:
    """Store only the ID (no details) so the posting is skipped on later runs."""
    with connect() as c:
        c.executemany("INSERT OR IGNORE INTO seen_ids VALUES (?,?,?)", [(u, kind, run_date) for u in uids])


def hold_postings(items: List[tuple], run_date: str) -> None:
    """items: [(Posting, why kept)] held for the user to review instead of being scored."""
    import dataclasses
    import json
    with connect() as c:
        c.executemany("INSERT OR IGNORE INTO held_postings VALUES (?,?,?,?,?)",
                      [(p.uid, p.company, why, json.dumps(dataclasses.asdict(p)), run_date) for p, why in items])


def held_summary() -> List[dict]:
    """[{company, n, held_on}] for every company with postings waiting for review."""
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT company, COUNT(*) AS n, MIN(held_on) AS held_on FROM held_postings "
            "GROUP BY company ORDER BY company")]


def held_postings(company: str) -> List[tuple]:
    """[(Posting, why kept, held on)] waiting for review for one company, newest first."""
    import json
    from .fetchers import Posting
    with connect() as c:
        rows = list(c.execute("SELECT * FROM held_postings WHERE company=?", (company,)))
    out = [(Posting(**json.loads(r["data"])), r["why"], r["held_on"]) for r in rows]
    return sorted(out, key=lambda t: t[0].posted or "", reverse=True)


def drop_held(uids: List[str]) -> None:
    with connect() as c:
        c.executemany("DELETE FROM held_postings WHERE uid=?", [(u,) for u in uids])


def forget_filtered_ids() -> int:
    """Used by --recheck after loosening a rule: filtered-out postings get looked at again."""
    with connect() as c:
        return c.execute("DELETE FROM seen_ids WHERE kind='filtered'").rowcount


def checked_companies() -> set:
    with connect() as c:
        return {r["company"] for r in c.execute("SELECT company FROM companies_checked")}


def last_reads() -> dict:
    """{company (lower case): date of its last complete read}. Older databases fall back to the
    first check date."""
    with connect() as c:
        return {r["company"]: r["last_read"] or r["first_checked"]
                for r in c.execute("SELECT company, first_checked, last_read FROM companies_checked")}


def mark_company_checked(company: str, run_date: str) -> None:
    with connect() as c:
        c.execute("INSERT INTO companies_checked (company, first_checked, last_read) VALUES (?,?,?) "
                  "ON CONFLICT(company) DO UPDATE SET last_read=excluded.last_read",
                  (company.strip().lower(), run_date, run_date))


def add_run_failures(run_id: int, failures: List[tuple], kind: str = "failed") -> None:
    """failures: [(company name, error text)] for companies whose fetch failed in this run.
    kind "partial": the company stopped partway; what was read is kept, the rest is read next run."""
    with connect() as c:
        c.executemany("INSERT INTO run_failures (run_id, company, error, kind) VALUES (?,?,?,?)",
                      [(run_id, name, err[:500], kind) for name, err in failures])


def search_ids(company: str) -> set:
    """Source IDs of every job a search page has returned for this company."""
    prefix = f"{company}|"
    with connect() as c:
        return {r["uid"][len(prefix):] for r in
                c.execute("SELECT uid FROM search_ids WHERE uid LIKE ? ESCAPE '\\'",
                          (prefix.replace("%", "\\%").replace("_", "\\_") + "%",))}


def add_search_ids(uids: List[str], run_date: str) -> None:
    with connect() as c:
        c.executemany("INSERT OR IGNORE INTO search_ids VALUES (?,?)", [(u, run_date) for u in uids])


def reader_state(company: str) -> dict:
    """{'sweep_due', 'resume_query', 'resume_page', 'last_sweep', 'last_complete'} (empty values if new)."""
    with connect() as c:
        r = c.execute("SELECT * FROM reader_state WHERE company=?", (company,)).fetchone()
    keys = ("sweep_due", "resume_query", "resume_page", "last_sweep", "last_complete")
    return {k: (r[k] if r else None) for k in keys}


def save_reader_state(company: str, state: dict) -> None:
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO reader_state VALUES (?,?,?,?,?,?)",
                  (company, int(bool(state.get("sweep_due"))), state.get("resume_query"),
                   state.get("resume_page"), state.get("last_sweep"), state.get("last_complete")))


def missing_board(company: str) -> Optional[sqlite3.Row]:
    """The company's "board not found" record (board, since, last_checked), or None."""
    with connect() as c:
        return c.execute("SELECT * FROM missing_boards WHERE company=?", (company,)).fetchone()


def set_missing_board(company: str, board: str, today: str) -> None:
    """Record (or re-confirm) that this board entry answered 404; keeps the first date it went missing."""
    old = missing_board(company)
    since = old["since"] if old and old["board"] == board else today
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO missing_boards VALUES (?,?,?,?)", (company, board, since, today))


def clear_missing_board(company: str) -> None:
    with connect() as c:
        c.execute("DELETE FROM missing_boards WHERE company=?", (company,))


def failures_for(run_ids: List[int]) -> dict:
    """{run_id: [rows]} of failed companies, for showing on the run's day page."""
    if not run_ids:
        return {}
    with connect() as c:
        rows = c.execute(f"SELECT * FROM run_failures WHERE run_id IN ({','.join('?' * len(run_ids))}) "
                         "ORDER BY company", run_ids).fetchall()
    out: dict = {}
    for r in rows:
        out.setdefault(r["run_id"], []).append(r)
    return out


def mark_failures_retried(run_id: int, companies: List[str], retry_run_id: int) -> None:
    with connect() as c:
        c.executemany("UPDATE run_failures SET retried_by=? WHERE run_id=? AND company=?",
                      [(retry_run_id, run_id, n) for n in companies])


def start_run(run_date: str, now: str, trigger: str) -> int:
    with connect() as c:
        cur = c.execute("INSERT INTO runs (run_date, started_at, trigger, status) VALUES (?,?,?,?)",
                        (run_date, now, trigger, "running"))
        return cur.lastrowid


def finish_run(run_id: int, now: str, status: str, fetched: int, matched: int, new: int, message: str) -> None:
    with connect() as c:
        c.execute("UPDATE runs SET finished_at=?, status=?, fetched=?, matched=?, new=?, message=? WHERE id=?",
                  (now, status, fetched, matched, new, message, run_id))


def run_dates() -> List[sqlite3.Row]:
    with connect() as c:
        return list(c.execute(
            # days with a run, plus days with a posting added manually or found by a careers page search
            "SELECT run_date FROM runs UNION SELECT run_date FROM postings WHERE source IS NOT NULL "
            "ORDER BY run_date DESC"))


def runs_on(run_date: str) -> List[sqlite3.Row]:
    with connect() as c:
        return list(c.execute("SELECT * FROM runs WHERE run_date=? ORDER BY id", (run_date,)))


def latest_run() -> Optional[sqlite3.Row]:
    with connect() as c:
        return c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()


def hidden_count(run_date: str, min_score: int) -> int:
    with connect() as c:
        return c.execute("SELECT COUNT(*) FROM postings WHERE run_date=? AND score<? "
                         "AND COALESCE(source, '') != 'manual'",
                         (run_date, min_score)).fetchone()[0]


def postings_for_links() -> List[sqlite3.Row]:
    with connect() as c:
        return list(c.execute("SELECT company, title, url, score, posted, run_date FROM postings"))


def postings_on(run_date: str, min_score: int) -> List[sqlite3.Row]:
    with connect() as c:
        return list(c.execute(
            # best fit first; ties: most recently posted first, unknown dates last
            # manual postings always show, whatever their score
            "SELECT * FROM postings WHERE run_date=? AND (score>=? OR source='manual') "
            "ORDER BY score DESC, posted IS NULL, posted DESC, company, title",
            (run_date, min_score)))


def get_postings(uids: List[str]) -> List[sqlite3.Row]:
    with connect() as c:
        q = ",".join("?" * len(uids))
        return list(c.execute(f"SELECT * FROM postings WHERE uid IN ({q})", uids)) if uids else []


def add_pending_rows(rows: List[tuple]) -> None:
    with connect() as c:
        c.executemany("INSERT INTO pending_sheet_rows (date, company, role, score, days, url) "
                      "VALUES (?,?,?,?,?,?)", rows)


def pending_rows() -> List[sqlite3.Row]:
    with connect() as c:
        return list(c.execute("SELECT * FROM pending_sheet_rows ORDER BY id"))


def clear_pending_rows(ids: List[int]) -> None:
    with connect() as c:
        c.executemany("DELETE FROM pending_sheet_rows WHERE id=?", [(i,) for i in ids])
