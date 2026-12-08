"""Postings held for review: when a company suddenly has many more new postings than usual in one
daily run (more than max_new_per_company), run_daily.py holds them instead of scoring them. The web
app lists them; the user checks the ones to score, and the rest are skipped for good.

Scored ones go on today's list, exactly as if the daily run had scored them. Skipped ones are
remembered as seen ("held-skipped"), so they never come back. A posting whose scoring fails stays
held, so it can be tried again.
"""
from __future__ import annotations

import datetime as dt
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

from . import db
from .config import load_settings

STATUS: dict = {}            # company -> {"running", "scored", "skipped", "failed", "cost"}
_lock = threading.Lock()


def decide(company: str, chosen: List[str], settings: Optional[dict] = None) -> dict:
    """Score the held postings in `chosen` (uids) and skip the rest of the company's held postings."""
    from . import claude_client
    from .config import resume_path
    from .resume import resume_text
    from .scorer import score_posting

    settings = settings or load_settings()
    items = db.held_postings(company)
    wanted = set(chosen)
    pick = [(p, why) for p, why, _ in items if p.uid in wanted]
    skip = [p.uid for p, _, _ in items if p.uid not in wanted]
    today = dt.date.today().isoformat()
    state = {"running": True, "scored": 0, "skipped": len(skip), "failed": 0, "cost": 0.0, "to_score": len(pick)}
    with _lock:
        STATUS[company] = state
    db.remember_ids(skip, "held-skipped", today)
    db.drop_held(skip)
    if pick:
        model, resume = settings["models"]["scoring"], resume_text(resume_path(settings))

        def one(item):
            p, why = item
            m = claude_client.start_meter(float("inf"))
            try:
                return p, why, score_posting(model, resume, p), m.spent, None
            except Exception as e:  # noqa: BLE001 - stays held, so it can be tried again
                return p, why, None, m.spent, e
            finally:
                claude_client.stop_meter()

        with ThreadPoolExecutor(max_workers=4) as pool:
            for p, why, s, cost, err in pool.map(one, pick):
                state["cost"] = round(state["cost"] + cost, 4)
                if err:
                    state["failed"] += 1
                    continue
                db.save_posting(p, why, s["score"], s["reason"], today,
                                dt.datetime.now().isoformat(timespec="seconds"))
                db.drop_held([p.uid])
                state["scored"] += 1
    state["running"] = False
    return state


def start(company: str, chosen: List[str]) -> None:
    with _lock:
        STATUS[company] = {"running": True, "scored": 0, "skipped": 0, "failed": 0, "cost": 0.0,
                           "to_score": len(chosen)}
    threading.Thread(target=decide, args=(company, chosen), daemon=True).start()
