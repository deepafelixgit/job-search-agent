"""The daily job: fetch -> filter -> skip already-seen -> score -> save.

Run it yourself with:   .venv/bin/python run_daily.py
Show the resume text:   .venv/bin/python run_daily.py --show-resume
Test feeds, no Claude:  .venv/bin/python run_daily.py --dry-run [--only Cursor SpaceX]
After loosening a rule: .venv/bin/python run_daily.py --recheck
   (postings that failed the rules before get checked again on the next run)

How "new" works:
- A posting is looked at once. If it fails the rules, only its ID is stored.
  If it passes, its full details and score are stored.
- The first time a company is checked (including every company on the first
  run after this was added), only postings published in the last
  `first_check_days` days are scored; older ones are just remembered as seen.
- On later runs, a posting not seen before is scored only if it was posted no more than
  `first_check_days` days before the company's last complete read (postings with no date are
  scored). So a reader that starts reaching further back doesn't fill the day with old postings.
"""
from __future__ import annotations

import warnings

warnings.filterwarnings("ignore", message=".*OpenSSL.*")

import argparse  # noqa: E402
import datetime as dt  # noqa: E402
import fcntl  # noqa: E402
import sys  # noqa: E402
import traceback  # noqa: E402
from collections import Counter  # noqa: E402
from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: E402

from agent import db, http  # noqa: E402
from agent.config import DATA_DIR, LOG_DIR, load_settings, resume_path  # noqa: E402
from agent.fetchers import BOARD_NOT_FOUND, BoardNotFound, fetch_company  # noqa: E402
from agent.filters import apply_filters  # noqa: E402
from agent.resume import resume_text  # noqa: E402
from agent.scorer import score_posting  # noqa: E402


RECHECK_MISSING_DAYS = 7      # a board that answered "not found" is asked again once a week
MAX_NEW_PER_COMPANY = 15      # default for max_new_per_company in settings.yaml (0 turns it off)
SERIAL_BOARDS = {"eightfold"}  # boards whose companies are read one after another, never at once


def read_all(companies, fetch):
    """fetch(company) for every company, 6 job boards at a time (see agent/http.py), in the same order.
    Eightfold sites (Microsoft, Qualcomm, Netflix, PayPal, NetApp) are read one after another, never
    at the same time: their 429s arrive together, as if they share one limit."""
    serial = [i for i, c in enumerate(companies) if c.get("board") in SERIAL_BOARDS]
    results = [None] * len(companies)

    def one(i):
        results[i] = fetch(companies[i])

    def in_turn():
        for i in serial:
            one(i)

    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = [pool.submit(in_turn)] if serial else []
        jobs += [pool.submit(one, i) for i in range(len(companies)) if i not in set(serial)]
        for j in jobs:
            j.result()
    return results


def board_key(company: dict) -> str:
    """Which board entry a company reads; a changed entry in settings.yaml is read again at once."""
    return f"{company.get('board', '')}:{company.get('board_id') or company.get('url') or ''}"


def log(msg: str) -> None:
    line = f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with open(LOG_DIR / "runs.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def run(trigger: str = "manual", dry_run: bool = False, only: list = None, retry_of: int = None) -> dict:
    """only: company names to read (e.g. the failed companies of an earlier run); default all.
    retry_of: the run whose failed companies this run retries (recorded on that run)."""
    settings = load_settings()
    for host in settings.get("log_requests_for") or []:     # request log, for diagnosing a site's limits
        http.log_requests(str(host), str(LOG_DIR / "requests.log"))
    lock = open(DATA_DIR / "run.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("Another run is already in progress - skipping.")
        return {"status": "busy"}

    today = dt.date.today().isoformat()
    run_id = None if dry_run else db.start_run(today, dt.datetime.now().isoformat(timespec="seconds"), trigger)
    fetched, matched, new, problems = 0, 0, 0, []
    try:
        resume = resume_text(resume_path(settings))
        window_days = int(settings.get("first_check_days", 7) or 7)
        cutoff = (dt.date.today() - dt.timedelta(days=window_days)).isoformat()
        already_checked = db.checked_companies()
        all_postings, first_time, fetched_ok = [], set(), []
        companies = settings.get("companies", [])
        if only:
            wanted = {n.strip().lower() for n in only}
            companies = [c for c in companies if c.get("name", "").strip().lower() in wanted]
            log(f"Reading only {len(companies)} companies: " + ", ".join(c["name"] for c in companies))
        seen = frozenset(db.seen_uids())
        paused = [c for c in companies if str(c.get("paused_until") or "") > today]
        for c in paused:       # e.g. a site that refused too many requests: give its limit time to reset
            log(f"{c['name']}: paused until {c['paused_until']} (paused_until in settings.yaml) - not read")
        companies = [c for c in companies if c not in paused]

        not_found = []                                      # (company, note): boards that answered 404
        recheck_before = (dt.date.today() - dt.timedelta(days=RECHECK_MISSING_DAYS)).isoformat()
        for c in list(companies):
            gone = db.missing_board(c["name"])
            if gone and gone["board"] == board_key(c) and (gone["last_checked"] or "") > recheck_before:
                next_check = dt.date.fromisoformat(gone["last_checked"]) + dt.timedelta(days=RECHECK_MISSING_DAYS)
                note = (f"{BOARD_NOT_FOUND} (not found since {gone['since']}; not asked again until {next_check}, "
                        "or sooner if its entry in settings.yaml changes)")
                not_found.append((c["name"], note))
                problems.append(f"{c['name']}: {note}")
                log(f"{c['name']}: {note}")
                companies.remove(c)

        def _fetch(company):
            first = company.get("name", "").strip().lower() not in already_checked
            try:
                return fetch_company(company, known=seen, older_than=cutoff if first else None), None
            except Exception as e:
                return None, e

        failed, partial = [], []                            # (company, error) for this run
        reader_saves = []                                   # (company, reader state, search IDs) to save
        fetched_lists = read_all(companies, _fetch)
        for company, (found, err) in zip(companies, fetched_lists):
            name = company.get("name")
            try:
                if err:
                    raise err
                stopped = getattr(found, "error", "")
                ids = getattr(found, "search_ids", set())
                reader_saves.append((name, getattr(found, "state", None), ids))
                if stopped and not found and not ids:
                    raise RuntimeError(stopped)             # nothing read at all: a failure, as before
                all_postings += found
                if name.strip().lower() not in already_checked:
                    first_time.add(name)
                if stopped:
                    # keep and score what was read; the company is read further on the next run
                    where = getattr(found, "stopped_at", "") or "partway"
                    note = f"partial: stopped at {where} ({stopped[:200]})"
                    problems.append(f"{name}: {note}")
                    partial.append((name, note))
                    log(f"{name}: {len(found)} postings fetched - PARTIAL, stopped at {where} ({stopped[:200]}); "
                        "the rest is read on the next run")
                    continue
                fetched_ok.append(name)
                log(f"{name}: {len(found)} postings fetched"
                    + (f" ({found.mode})" if getattr(found, "mode", "") else "")
                    + (f" (first check: only the last {window_days} days count)" if name in first_time else ""))
            except BoardNotFound as e:                      # retried once already; retrying more won't help
                problems.append(f"{name}: {e}")
                not_found.append((name, str(e)))
                log(f"{name}: {e}. Check its careers page and update its entry in settings.yaml.")
                if not dry_run:
                    db.set_missing_board(name, board_key(company), today)
            except Exception as e:
                problems.append(f"{name}: {e}")
                failed.append((name, str(e)))
                log(f"{name}: FAILED to fetch ({e})")
        fetched = len(all_postings)

        unseen = [p for p in all_postings if p.uid not in seen]
        kept = apply_filters(settings, unseen)
        kept_uids = {p.uid for p, _ in kept}
        filtered_out = [p.uid for p in unseen if p.uid not in kept_uids]
        # A posting counts as new only if it was posted recently. First check: the last
        # first_check_days days. Later runs: no more than first_check_days before the company's last
        # complete read, so a reader that suddenly reaches further back (a changed search, a moved
        # board) doesn't bring months-old postings into today's list. Postings with no date are kept.
        reads = db.last_reads()

        def oldest_wanted(company):
            last = reads.get(company.strip().lower())
            if company in first_time or not last:
                return cutoff
            return (dt.date.fromisoformat(last) - dt.timedelta(days=window_days)).isoformat()

        too_old = [p for p, _ in kept if p.posted and p.posted < oldest_wanted(p.company)]
        too_old_uids = {p.uid for p in too_old}
        fresh = [(p, why) for p, why in kept if p.uid not in too_old_uids]
        matched = len(kept)

        # Safety net: a company that suddenly has many more new postings than usual (a changed search,
        # a site that starts listing old or unrelated jobs) is held for review instead of scored.
        # A first check is expected to be large, so it isn't held.
        limit = int(settings.get("max_new_per_company", MAX_NEW_PER_COMPANY) or 0)
        counts = Counter(p.company for p, _ in fresh)
        spikes = {c: n for c, n in counts.items() if limit and n > limit and c not in first_time}
        held = [(p, why) for p, why in fresh if p.company in spikes]
        fresh = [(p, why) for p, why in fresh if p.company not in spikes]
        for c, n in sorted(spikes.items()):
            log(f"{c}: {n} new postings, many more than usual (more than {limit}) - held for you to review "
                "on the web app, not scored")
        log(f"{len(unseen)} postings not seen before; {matched} passed the filters; "
            f"{len(too_old)} skipped as too old (posted more than {window_days} days before the company's "
            f"last complete read; on a first check, more than {window_days} days ago); "
            f"{len(held)} held for review; {len(fresh)} to score")

        if dry_run:
            for p, why in kept:
                tag = "OLD " if p.uid in too_old_uids else "HELD" if p.company in spikes else "NEW "
                print(f"  {tag}| {p.company} | {p.title} | {p.location_display} | posted: {p.posted or '-'} | "
                      f"pay top: {p.pay_top or '-'} | kept because: {why}")
            return {"status": "dry-run", "matched": matched, "new": len(fresh), "held": len(held)}

        # Only companies that were read completely are marked as checked; a failed or partial company
        # keeps its first-check window (first_check_days) for the next complete read.
        db.add_run_failures(run_id, failed)
        db.add_run_failures(run_id, partial, kind="partial")
        db.add_run_failures(run_id, not_found, kind="not_found")
        for name in fetched_ok + [n for n, _ in partial]:
            if db.missing_board(name):
                db.clear_missing_board(name)                # its board answered again
        for name, state, ids in reader_saves:
            if state is not None:
                db.save_reader_state(name, state)
            if ids:
                db.add_search_ids([f"{name}|{i}" for i in ids], today)
        if retry_of:
            db.mark_failures_retried(retry_of, [c["name"] for c in companies], run_id)
        db.remember_ids(filtered_out, "filtered", today)
        db.remember_ids(list(too_old_uids), "old", today)
        db.hold_postings(held, today)
        for name in fetched_ok:
            db.mark_company_checked(name, today)

        model = settings["models"]["scoring"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(score_posting, model, resume, p): (p, why) for p, why in fresh}
            for fut in as_completed(futures):
                p, why = futures[fut]
                try:
                    s = fut.result()
                    db.save_posting(p, why, s["score"], s["reason"], today,
                                    dt.datetime.now().isoformat(timespec="seconds"))
                    new += 1
                    log(f"  scored {s['score']}/10: {p.company} - {p.title}")
                except Exception as e:  # not saved -> it will be retried on the next run
                    problems.append(f"Scoring failed for {p.company} - {p.title}: {e}")
                    log(f"  scoring FAILED (will retry next run): {p.company} - {p.title}: {e}")

        status = "ok" if not problems else "ok, with problems"
        message = f"{fetched} fetched, {len(unseen)} not seen before, {matched} matched, " \
                  f"{len(too_old)} too old, {new} new and scored." + \
                  (f" Held for review (many more new postings than usual): "
                   + ", ".join(f"{c} ({n})" for c, n in sorted(spikes.items())) + "." if spikes else "") + \
                  (" Problems: " + " | ".join(problems) if problems else "")
        db.finish_run(run_id, dt.datetime.now().isoformat(timespec="seconds"), status, fetched, matched, new, message)
        log("Run finished: " + message)
        return {"status": status, "new": new, "message": message}
    except Exception as e:
        with open(LOG_DIR / "runs.log", "a", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        if run_id:
            db.finish_run(run_id, dt.datetime.now().isoformat(timespec="seconds"), "failed",
                          fetched, matched, new, f"Run failed: {e}")
        log(f"Run FAILED: {e}")
        return {"status": "failed", "message": str(e)}
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--show-resume", action="store_true", help="print the text extracted from the resume")
    ap.add_argument("--dry-run", action="store_true", help="fetch + filter only; no Claude calls, nothing saved")
    ap.add_argument("--recheck", action="store_true",
                    help="forget postings that failed the rules, so the next run checks them again")
    ap.add_argument("--trigger", default="manual")
    ap.add_argument("--only", nargs="+", metavar="COMPANY", help="read only these companies (e.g. to test a board)")
    args = ap.parse_args()
    if args.recheck:
        n = db.forget_filtered_ids()
        print(f"{n} filtered-out postings will be checked again on the next run.")
        sys.exit(0)
    if args.show_resume:
        print(resume_text(resume_path(load_settings())))
        sys.exit(0)
    result = run(trigger=args.trigger, dry_run=args.dry_run, only=args.only)
    sys.exit(1 if result.get("status") == "failed" else 0)
