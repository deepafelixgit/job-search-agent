"""Local web app: http://127.0.0.1:5055  (only reachable from this Mac).

Start it with:  .venv/bin/python app.py     (or double-click "Start Job Agent.command")
"""
from __future__ import annotations

import warnings

warnings.filterwarnings("ignore", message=".*OpenSSL.*")

import datetime as dt  # noqa: E402
import hashlib  # noqa: E402
import secrets  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import uuid  # noqa: E402
import webbrowser  # noqa: E402
from pathlib import Path  # noqa: E402

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for  # noqa: E402

from agent import app_queue, careers_search, claude_runner, company_lookup, db, held, manual  # noqa: E402
from agent.config import OUTPUT_DIR, load_settings  # noqa: E402
from agent.generate import generate, record_in_spreadsheet  # noqa: E402
from agent.sheet import is_open_in_excel  # noqa: E402

HOST, PORT = "127.0.0.1", 5055
app = Flask(__name__)
CSRF_TOKEN = secrets.token_urlsafe(32)   # stops other websites from pressing buttons in this app
JOBS: dict = {}                          # background "create resume" jobs, by id
RUN_STATE = {"running": False, "last": None}

# A running app keeps the code it started with. If the code changes afterwards, this copy would keep
# using the old code (that's how applications went through the old API path). So the app notes its code
# at startup, shows a banner when the code has changed, and refuses to create or run anything until it's
# restarted.
APP_DIR = Path(__file__).resolve().parent
BLOCKED_WHEN_STALE = {"create", "run_now", "retry_failed", "queue_resume", "score_posting", "rescore",
                      "careers_search_start", "careers_search_score", "careers_search_add", "held_decide",
                      "careers_search_company", "careers_search_forget"}


def code_fingerprint() -> str:
    files = [APP_DIR / "app.py", *sorted((APP_DIR / "agent").glob("*.py")),
             *sorted((APP_DIR / "templates").glob("*.html")), APP_DIR / "run_daily.py"]
    h = hashlib.sha256()
    for f in files:
        if f.exists():
            h.update(f"{f.name}:{f.stat().st_mtime_ns}:{f.stat().st_size};".encode())
    return h.hexdigest()


STARTUP_CODE = code_fingerprint()


def code_is_stale() -> bool:
    return code_fingerprint() != STARTUP_CODE


@app.before_request
def local_only():
    if request.host.split(":")[0] not in ("127.0.0.1", "localhost"):
        abort(403)
    if request.method == "POST" and request.form.get("csrf") != CSRF_TOKEN:
        abort(403)
    if request.endpoint in BLOCKED_WHEN_STALE and code_is_stale():
        return (render_template("stale.html", dates=db.run_dates()), 409)


@app.context_processor
def inject():
    return {"csrf": CSRF_TOKEN, "run_state": RUN_STATE, "code_stale": code_is_stale()}


# ------------------------------------------------------------------ pages

@app.route("/")
def home():
    dates = db.run_dates()
    if dates:
        return redirect(url_for("day", run_date=dates[0]["run_date"]))
    return render_template("day.html", dates=[], run_date=None, postings=[], runs=[], min_score=0, hidden=0,
                           failures={}, sheet_msg=request.args.get("sheet_msg"))


def _with_days(rows):
    """Add 'days' = days from the feed's published date to the day the posting
    was scored (0 = posted that same day; None = Unknown)."""
    out = []
    for r in rows:
        d = dict(r)
        try:
            scored = dt.date.fromisoformat(d.get("run_date") or "")
            d["days"] = max(0, (scored - dt.date.fromisoformat(d.get("posted") or "")).days)
        except ValueError:
            d["days"] = None
        out.append(d)
    return out


@app.route("/day/<run_date>")
def day(run_date):
    return _render_day(run_date)


def _render_day(run_date, **extra):
    settings = load_settings()
    min_score = int(settings.get("display", {}).get("min_score_to_show", 0) or 0)
    postings = _with_days(db.postings_on(run_date, min_score))
    for p in postings:                       # manual postings: the filters they'd have failed
        p["warnings"] = _warnings(settings, p) if p.get("source") == "manual" else []
    return render_template("day.html", dates=db.run_dates(), run_date=run_date,
                           postings=postings, runs=db.runs_on(run_date),
                           failures=db.failures_for([r["id"] for r in db.runs_on(run_date)]),
                           hidden=db.hidden_count(run_date, min_score),
                           min_score=min_score, error=request.args.get("error"),
                           sheet_msg=request.args.get("sheet_msg"), pending=len(db.pending_rows()),
                           held=db.held_summary(), **extra)


def _warnings(settings, row):
    return manual.warnings_for(settings, row["company"], row["title"], row["location"], row["pay_top"], row["score"])


# ------------------------------------------------------------------ score a posting (manual)

def _manual_result(uid, existing):
    settings = load_settings()
    row = dict(db.get_postings([uid])[0])
    row["warnings"] = _warnings(settings, row)
    row["existing"] = existing
    return row


@app.route("/score-posting", methods=["POST"])
def score_posting():
    f = request.form
    form = {k: f.get(k, "") for k in ("url", "text", "company", "title", "location", "pay")}
    today = dt.date.today().isoformat()
    try:
        res = manual.submit(**form)
    except (manual.NeedsPaste, manual.Blocked) as e:
        return _render_day(today, manual_error=str(e), manual_form=form,
                           manual_blocked=isinstance(e, manual.Blocked))
    except Exception as e:      # e.g. scoring failed: show it, keep what was typed
        return _render_day(today, manual_error=f"Scoring failed: {e}", manual_form=form)
    row = _manual_result(res["uid"], res["existing"])
    return _render_day(row["run_date"] if res["existing"] else today, manual_result=row)


@app.route("/rescore", methods=["POST"])
def rescore():
    uid = request.form.get("uid", "")
    if not db.get_postings([uid]):
        abort(404)
    try:
        manual.rescore(load_settings(), uid)
    except Exception as e:
        row = _manual_result(uid, True)
        return _render_day(row["run_date"], manual_result=row, manual_error=f"Rescoring failed: {e}")
    row = _manual_result(uid, False)
    row["rescored"] = True
    return _render_day(row["run_date"], manual_result=row)


# ------------------------------------------------------------------ run now

def _run_in_background(**kwargs):
    from run_daily import run
    try:
        RUN_STATE["last"] = run(**dict({"trigger": "web"}, **kwargs))
    finally:
        RUN_STATE["running"] = False


@app.route("/run-now", methods=["POST"])
def run_now():
    if not RUN_STATE["running"]:
        RUN_STATE["running"] = True
        threading.Thread(target=_run_in_background, daemon=True).start()
    return redirect(request.referrer or url_for("home"))


@app.route("/retry-failed", methods=["POST"])
def retry_failed():
    """Read again only the companies whose fetch failed in one run."""
    run_id = int(request.form.get("run_id", "0") or 0)
    names = [r["company"] for r in db.failures_for([run_id]).get(run_id, [])
             if not r["retried_by"] and r["kind"] not in ("partial", "not_found")]
    # partial ones continue on the next run; a board that isn't found needs its settings.yaml entry fixed
    if names and not RUN_STATE["running"] and not _run_lock_held():
        RUN_STATE["running"] = True
        threading.Thread(target=_run_in_background, daemon=True,
                         kwargs={"trigger": "retry", "only": names, "retry_of": run_id}).start()
    return redirect(request.referrer or url_for("home"))


def _run_lock_held() -> bool:
    """True if a run (from this app or the 10 AM schedule) is in progress right now."""
    import fcntl
    from agent.config import DATA_DIR
    DATA_DIR.mkdir(exist_ok=True)
    with open(DATA_DIR / "run.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True


@app.route("/api/run-status")
def run_status():
    latest = db.latest_run()
    return jsonify({"running": RUN_STATE["running"] or _run_lock_held(),
                    "latest_date": latest["run_date"] if latest else None})


# ------------------------------------------------------------------ create resumes

@app.route("/create", methods=["POST"])
def create():
    uids = request.form.getlist("uid")
    back = request.form.get("run_date") or ""
    if not uids:
        return redirect(url_for("day", run_date=back, error="Please check at least one posting first."))
    if (load_settings().get("generation_mode") or "claude_code") != "api":
        # Claude Code (your Claude plan, no API cost) writes them, one at a time, in the background
        posts = db.get_postings(uids)
        app_queue.add([{"uid": p["uid"], "company": p["company"], "title": p["title"], "url": p["url"]}
                       for p in posts])
        ok, msg = claude_runner.start()
        return redirect(url_for("queue_page", msg=None if ok else msg, info=msg if ok else None))
    if is_open_in_excel():
        return redirect(url_for("day", run_date=back,
                                error="Applications.xlsx is open in Excel. Please close it and try again."))
    job_id = uuid.uuid4().hex[:10]
    posts = db.get_postings(uids)
    JOBS[job_id] = {"done": False, "run_date": back,
                    "items": {p["uid"]: {"company": p["company"], "title": p["title"], "status": "Waiting…"}
                              for p in posts},
                    "result": None}

    def progress(uid, msg):
        JOBS[job_id]["items"][uid]["status"] = msg

    def work():
        try:
            JOBS[job_id]["result"] = generate(uids, progress)
        except Exception as e:  # unexpected failure - show it on the page
            JOBS[job_id]["result"] = {"results": [], "sheet": {"ok": True}, "error": str(e)}
        JOBS[job_id]["done"] = True

    threading.Thread(target=work, daemon=True).start()
    return redirect(url_for("job", job_id=job_id))


# ------------------------------------------------------------------ search a careers page

def _search_form(**extra):
    settings = load_settings()
    h = careers_search.history()
    last = dict({"period": str(settings.get("careers_search_max_age_days", 10)), "staff": True, "senior": True},
                **{k: v for k, v in (h.get("last") or {}).items() if v is not None})
    return render_template("careers_search.html", dates=db.run_dates(), last=last, urls=h.get("urls", []),
                           known_companies=company_lookup.known(),
                           periods=careers_search.PERIODS, today=dt.date.today().isoformat(),
                           min_score=int(settings.get("careers_search_min_score", 6) or 6), **extra)


@app.route("/careers-search")
def careers_search_page():
    return _search_form(error=request.args.get("error"))


@app.route("/careers-search", methods=["POST"])
def careers_search_start():
    f = request.form
    query = (f.get("query") or f.get("url") or "").strip()
    params = {"url": "", "query": query, "company": f.get("company", "").strip(),
              "staff": f.get("staff") == "1", "senior": f.get("senior") == "1", "pick": f.get("pick") == "1",
              "period": f.get("period", "10"), "date_from": f.get("date_from", ""), "date_to": f.get("date_to", "")}
    if f.get("for_page", "").strip():          # an Apply link for a careers page that can't be read
        params["for_page"] = f.get("for_page", "").strip()
    if not query:
        return _search_form(error="Please type a company name or paste its careers link.", form=params)
    by_name = not company_lookup.is_link(query)
    if by_name:
        params["name"] = query
    else:
        params["url"] = company_lookup.as_link(query)
    if not (params["staff"] or params["senior"]):
        return _search_form(error="Please check at least one level.", form=params)
    try:
        careers_search.period_dates(params["period"], params["date_from"], params["date_to"])
    except careers_search.SearchError as e:
        return _search_form(error=str(e), form=params)
    careers_search.remember(params)
    confirmed = f.get("confirm_blocked") == "1"
    params["confirmed_blocked"] = confirmed
    state = careers_search.new_state(params)
    if by_name:
        known = company_lookup.remembered(query)
        if known:                                  # confirmed before: skip the lookup
            company_lookup.use(state, known, f'Used the match you confirmed on {known.get("confirmed_on")} for '
                                             f'"{query}": {known["name"]} on {known["system"]}. You can forget it '
                                             "on the search page.")
        else:
            state.update(status="finding", progress=f'Looking up "{query}"')
            careers_search.save(state)
            threading.Thread(target=company_lookup.start, args=(state, load_settings()), daemon=True).start()
            return redirect(url_for("careers_search_result", sid=state["id"]))
    careers_search.save(state)
    threading.Thread(target=careers_search.run, args=(state,), kwargs={"confirmed_blocked": confirmed},
                     daemon=True).start()
    return redirect(url_for("careers_search_result", sid=state["id"]))


@app.route("/careers-search/<sid>/company", methods=["POST"])
def careers_search_company(sid):
    """The person's answer to "Is this the company?" after a lookup by name."""
    state = careers_search.load(sid)
    if not state or state["status"] != "confirm_company":
        return redirect(url_for("careers_search_page"))
    choice = request.form.get("choice", "")
    if choice == "none":                           # "Not this company": show the others, or ask for the link
        state["rejected"] = True
        careers_search.save(state)
        return redirect(url_for("careers_search_result", sid=sid))
    try:
        company_lookup.choose(state, int(choice))
    except (ValueError, IndexError):
        return redirect(url_for("careers_search_result", sid=sid))
    except careers_search.SearchError as e:
        return redirect(url_for("careers_search_result", sid=sid, error=str(e)))
    careers_search.save(state)
    threading.Thread(target=careers_search.run, args=(state,),
                     kwargs={"confirmed_blocked": bool(state["params"].get("confirmed_blocked"))}, daemon=True).start()
    return redirect(url_for("careers_search_result", sid=sid))


@app.route("/careers-search/forget", methods=["POST"])
def careers_search_forget():
    company_lookup.forget(request.form.get("key", ""))
    return redirect(url_for("careers_search_page"))


@app.route("/careers-search/<sid>")
def careers_search_result(sid):
    state = careers_search.load(sid)
    if not state:
        return redirect(url_for("careers_search_page"))
    state.setdefault("min_score", int(load_settings().get("careers_search_min_score", 6) or 6))
    # results scored 6+: after scoring, and while waiting for "Score checked" (the ones scored earlier)
    dated, undated = careers_search.shown_items(state) if state["status"] in ("done", "needs_confirm") else ([], [])
    entry, why_not = careers_search.daily_entry(state) if state["status"] == "done" else (None, "")
    waiting = careers_search.waiting_items(state) if state["status"] == "needs_confirm" else []
    return render_template("careers_search_result.html", dates=db.run_dates(), s=state, dated=dated,
                           undated=undated, entry=entry, why_not=why_not, today=dt.date.today().isoformat(),
                           waiting=waiting,
                           info=request.args.get("info"), error=request.args.get("error"),
                           preview=request.args.get("preview") == "1")


@app.route("/api/careers-search/<sid>")
def careers_search_status(sid):
    state = careers_search.load(sid)
    if not state:
        abort(404)
    return jsonify({"status": state["status"], "progress": state.get("progress", "")})


@app.route("/careers-search/<sid>/score", methods=["POST"])
def careers_search_score(sid):
    state = careers_search.load(sid)
    if not state or state["status"] != "needs_confirm":
        return redirect(url_for("careers_search_result", sid=sid))
    chosen = request.form.getlist("pick_uid")
    if not chosen:
        return redirect(url_for("careers_search_result", sid=sid, error="Please check at least one posting to score."))
    state["status"] = "scoring"
    careers_search.save(state)
    threading.Thread(target=careers_search.score, args=(state,), kwargs={"chosen": chosen}, daemon=True).start()
    return redirect(url_for("careers_search_result", sid=sid))


@app.route("/careers-search/<sid>/add-company", methods=["POST"])
def careers_search_add(sid):
    state = careers_search.load(sid)
    if not state:
        return redirect(url_for("careers_search_page"))
    entry, why_not = careers_search.daily_entry(state)
    if not entry:
        return redirect(url_for("careers_search_result", sid=sid, error=why_not))
    try:
        careers_search.add_to_settings(entry, state["company"])
    except careers_search.SearchError as e:
        return redirect(url_for("careers_search_result", sid=sid, error=str(e)))
    state["source"]["in_settings"] = True
    careers_search.save(state)
    return redirect(url_for("careers_search_result", sid=sid,
                            info=f"{state['company']} was added to your daily search (settings.yaml). "
                                 "The next daily run includes it."))


# ------------------------------------------------------------------ postings held for review

@app.route("/held/<company>")
def held_review(company):
    rows = db.held_postings(company)
    status = held.STATUS.get(company)
    if not rows and not status:
        return redirect(url_for("home"))
    settings = load_settings()
    limit = int(settings.get("max_new_per_company", 15) or 0)
    today = dt.date.today()
    items = []
    for p, why, held_on in rows:
        try:
            days = (today - dt.date.fromisoformat(p.posted)).days if p.posted else None
        except ValueError:
            days = None
        items.append({"uid": p.uid, "title": p.title, "url": p.url, "location": p.location_display,
                      "posted": p.posted, "days": days, "why": why, "held_on": held_on, "pay_top": p.pay_top})
    return render_template("held.html", company=company, items=items, status=status, limit=limit,
                           unit_cost=careers_search.cost_per_posting(), today=today.isoformat(),
                           window=int(settings.get("first_check_days", 7) or 7),
                           error=request.args.get("error"))


@app.route("/held/<company>", methods=["POST"])
def held_decide(company):
    st = held.STATUS.get(company)
    if st and st.get("running"):
        return redirect(url_for("held_review", company=company))
    if request.form.get("action") == "skip_all":
        chosen = []
    else:
        chosen = request.form.getlist("pick_uid")
        if not chosen:
            return redirect(url_for("held_review", company=company,
                                    error="Check at least one posting to score, or use \"Skip all\"."))
    held.start(company, chosen)
    return redirect(url_for("held_review", company=company))


@app.route("/queue")
def queue_page():
    return render_template("queue.html", dates=db.run_dates(), error=request.args.get("msg"),
                           info=request.args.get("info"))


@app.route("/api/queue")
def queue_status():
    items = app_queue.items()
    return jsonify({"running": claude_runner.is_running(), "items": items[::-1],
                    "paused": any(it["status"] == app_queue.PAUSED for it in items)})


@app.route("/queue/resume", methods=["POST"])
def queue_resume():
    app_queue.resume_paused()
    ok, msg = claude_runner.start()
    return redirect(url_for("queue_page", msg=None if ok else msg, info=msg if ok else None))


@app.route("/job/<job_id>")
def job(job_id):
    if job_id not in JOBS:
        return redirect(url_for("home"))
    return render_template("job.html", job_id=job_id, job=JOBS[job_id], dates=db.run_dates())


@app.route("/api/job/<job_id>")
def job_status(job_id):
    if job_id not in JOBS:
        abort(404)
    return jsonify(JOBS[job_id])


@app.route("/sheet/retry", methods=["POST"])
def sheet_retry():
    res = record_in_spreadsheet([])
    msg = (f"Applications.xlsx updated ({res.get('added', 0)} row(s) added)." if res["ok"]
           else res["message"])
    back = request.form.get("run_date")
    return redirect(url_for("day", run_date=back, sheet_msg=msg) if back else url_for("home", sheet_msg=msg))


@app.route("/open-folder", methods=["POST"])
def open_folder():
    path = Path(request.form.get("path", "")).resolve()
    if OUTPUT_DIR.resolve() not in path.parents or not path.is_dir():
        abort(400)
    subprocess.run(["open", str(path)], check=False)
    return ("", 204)


if __name__ == "__main__":
    url = f"http://{HOST}:{PORT}"
    print(f"Job Search Agent is running at {url}  (press Control-C to stop)")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
