"""Background runs of discovery, Gmail sync and daily checks (from the scheduler or a UI button)."""
from __future__ import annotations

import json
import logging
import threading

from app import config, db, services
from app.models import utcnow

log = logging.getLogger(__name__)
_locks = {"discover": threading.Lock(), "gmail": threading.Lock()}


def _state(name: str, **kw) -> None:
    db.kv_set(f"run_{name}", json.dumps({"at": utcnow().isoformat(), **kw}))


def state(name: str) -> dict:
    raw = db.kv_get(f"run_{name}")
    return json.loads(raw) if raw else {}


def run_discover() -> None:
    lock = _locks["discover"]
    if not lock.acquire(blocking=False):
        return
    try:
        from app.discovery.store import run_discovery

        _state("discover", running=True)
        res = run_discovery()
        msg = f"{len(res.new_job_ids)} new, {res.closed} closed, {res.seen} checked"
        _state("discover", running=False, message=msg, errors=res.errors)
        if config.settings()["scoring"].get("auto_score"):
            for jid in res.new_job_ids:
                services.score_async(jid)
        services.mark_ghosted()
    except Exception as e:  # noqa: BLE001
        log.exception("discovery failed")
        _state("discover", running=False, message="failed", errors=[str(e)])
    finally:
        lock.release()


def run_gmail() -> None:
    from app.gmail import auth

    if not auth.is_authorized():
        _state("gmail", running=False, message="not connected")
        return
    lock = _locks["gmail"]
    if not lock.acquire(blocking=False):
        return
    try:
        from app.gmail.sync import sync

        _state("gmail", running=True)
        res = sync()
        msg = (f"{res.candidates} relevant, {res.matched} matched, {res.status_changes} status changes, "
               f"{res.new_jobs} new jobs, {res.unmatched} unmatched")
        _state("gmail", running=False, message=msg, errors=res.errors[:5])
    except Exception as e:  # noqa: BLE001
        log.exception("gmail sync failed")
        _state("gmail", running=False, message="failed", errors=[str(e)])
    finally:
        lock.release()


def start_in_background(name: str) -> None:
    fn = {"discover": run_discover, "gmail": run_gmail}[name]
    threading.Thread(target=fn, name=f"jt-{name}", daemon=True).start()
