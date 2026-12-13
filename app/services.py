"""Actions shared by the web UI, the CLI and the scheduler. Slow LLM work runs in a thread pool."""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

from app import config, db
from app import profile as prof
from app.models import Application, Company, Document, Job, utcnow
from app.tracker import documents
from app.tracker.status import add_event, set_status

log = logging.getLogger(__name__)

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="jt-llm")
_running: set[tuple[str, int]] = set()
_lock = threading.Lock()


def _set_task(job_id: int, state: Optional[str]) -> None:
    with db.session() as s:
        job = s.get(Job, job_id)
        if job:
            job.task_state = state
            s.add(job)
            s.commit()


def _submit(kind: str, job_id: int, fn) -> bool:
    key = (kind, job_id)
    with _lock:
        if key in _running:
            return False
        _running.add(key)
    _set_task(job_id, kind)

    def wrapper():
        try:
            fn(job_id)
            _set_task(job_id, None)
        except Exception as e:  # noqa: BLE001
            log.exception("%s failed for job %s", kind, job_id)
            _set_task(job_id, f"error: {kind} failed: {str(e)[:300]}")
        finally:
            with _lock:
                _running.discard(key)

    _pool.submit(wrapper)
    return True


def _company_name(s, job: Job) -> str:
    return s.get(Company, job.company_id).name if job.company_id else "Unknown company"


# ---------- scoring ----------

def score_now(job_id: int) -> dict[str, Any]:
    from app.llm.score import score_job

    with db.session() as s:
        job = s.get(Job, job_id)
        company = _company_name(s, job)
    res = score_job(job, company)
    with db.session() as s:
        job = s.get(Job, job_id)
        job.score = float(res["score"])
        job.score_summary = res["summary"]
        job.score_reasons = res.get("reasons") or []
        job.gaps = res.get("gaps") or []
        if res.get("language_requirements"):
            job.score_reasons = job.score_reasons + [f"Language: {res['language_requirements']}"]
        s.add(job)
        add_event(s, job, "scored", f"Fit score {job.score:g}/5: {job.score_summary}", source="system")
        threshold = config.settings()["scoring"].get("shortlist_threshold")
        if threshold and job.score >= float(threshold) and job.status == "discovered":
            set_status(s, job, "shortlisted", source="system", reason=f"score {job.score:g} ≥ {threshold}")
        s.commit()
    return res


def score_async(job_id: int) -> bool:
    return _submit("scoring", job_id, score_now)


# ---------- tailoring ----------

def tailor_now(job_id: int) -> tuple[int, int]:
    from app.llm.tailor import tailor
    from app.llm.verify import verify

    p = prof.load()
    with db.session() as s:
        job = s.get(Job, job_id)
        company = _company_name(s, job)
    tailored = tailor(job, company, p)
    try:
        issues = verify(tailored, p)
    except Exception as e:  # noqa: BLE001 - a failed check must be visible, not fatal
        from app.llm.verify import rule_check

        issues = rule_check(tailored, p) + [{"where": "verify", "issue": f"LLM fact check failed: {e}", "severity": "high"}]
    with db.session() as s:
        job = s.get(Job, job_id)
        resume, cover = documents.create_pair(s, job, tailored, issues, p)
        missing = tailored.get("keywords_missing") or []
        summary = f"Tailored resume v{resume.version} and cover letter v{cover.version}"
        if issues:
            summary += f" ({len(issues)} fact-check notes)"
        add_event(s, job, "document", summary, source="system",
                  data={"resume_id": resume.id, "cover_id": cover.id, "keywords_missing": missing})
        if job.status in ("discovered", "shortlisted"):
            set_status(s, job, "tailored", source="system")
        s.commit()
        return resume.id, cover.id


def tailor_async(job_id: int) -> bool:
    return _submit("tailoring", job_id, tailor_now)


# ---------- applying (manual, recorded) ----------

def record_application(
    job_id: int,
    *,
    applied_at=None,
    channel: str = "company_site",
    apply_url: Optional[str] = None,
    resume_doc_id: Optional[int] = None,
    cover_doc_id: Optional[int] = None,
    personal_info: Optional[dict] = None,
    answers: Optional[dict] = None,
    notes: Optional[str] = None,
) -> int:
    with db.session() as s:
        job = s.get(Job, job_id)
        app_ = Application(
            job_id=job_id,
            applied_at=applied_at or utcnow(),
            channel=channel,
            apply_url=apply_url or job.url,
            resume_doc_id=resume_doc_id,
            cover_doc_id=cover_doc_id,
            personal_info=personal_info if personal_info is not None else prof.personal_snapshot(),
            answers=answers if answers is not None else prof.answers(),
            notes=notes,
        )
        s.add(app_)
        s.flush()
        parts = [f"Applied via {channel.replace('_', ' ')}"]
        for label, did in (("resume", resume_doc_id), ("cover letter", cover_doc_id)):
            if did and (d := s.get(Document, did)):
                parts.append(f"{label} v{d.version}")
        add_event(s, job, "application", ", ".join(parts), data={"application_id": app_.id}, at=app_.applied_at)
        set_status(s, job, "applied", source="manual")
        s.commit()
        return app_.id


# ---------- periodic checks ----------

def mark_ghosted() -> int:
    """applied/acknowledged with no activity for N days → ghosted."""
    from datetime import timedelta

    from sqlmodel import select

    from app.models import aware

    days = int(config.settings()["tracking"]["ghosted_after_days"])
    cutoff = utcnow() - timedelta(days=days)
    n = 0
    with db.session() as s:
        for job in s.exec(select(Job).where(Job.status.in_(["applied", "acknowledged"]))).all():
            if aware(job.last_activity_at) < cutoff:
                if set_status(s, job, "ghosted", source="system", reason=f"no reply for {days} days"):
                    n += 1
        s.commit()
    return n
