"""Read new Gmail messages, classify them, link them to jobs and update statuses."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Optional

from sqlmodel import Session, select

from app import config, db
from app.discovery.base import Posting, norm
from app.discovery.store import get_or_create_company, upsert_posting
from app.gmail import parse
from app.gmail.classify import classify
from app.models import Application, Company, Contact, Email, Job, aware, utcnow
from app.tracker.status import APPLIED_OR_LATER, LABELS, add_event, set_status

log = logging.getLogger(__name__)

CATEGORY_STATUS = {
    "application_received": "acknowledged",
    "assessment": "assessment",
    "interview_invite": "interview",
    "offer": "offer",
    "rejection": "rejected",
}
ACTIVE_FOR_MATCH = ["shortlisted", "tailored", "applied", "acknowledged", "assessment", "interview", "offer", "ghosted"]


@dataclass
class SyncResult:
    fetched: int = 0
    candidates: int = 0
    classified: int = 0
    matched: int = 0
    status_changes: int = 0
    new_jobs: int = 0
    unmatched: int = 0
    errors: list[str] = field(default_factory=list)


# ---------- matching ----------

def _similar(a: str, b: str) -> float:
    return SequenceMatcher(None, norm(a), norm(b)).ratio()


def _company_matches(company: Company, name: str, from_domain: str) -> bool:
    if parse.domain_matches(from_domain, company.domain):
        return True
    n1, n2 = norm(company.name), norm(name)
    return bool(n1 and n2) and (n1 == n2 or n1 in n2 or n2 in n1)


def match_job(s: Session, e: parse.ParsedEmail, cls: dict[str, Any]) -> tuple[Optional[Job], Optional[str]]:
    # 1. Same Gmail thread as an email already linked to a job.
    prev = s.exec(select(Email).where(Email.thread_id == e.thread_id, Email.job_id.is_not(None))).first()
    if prev:
        return s.get(Job, prev.job_id), "thread"
    candidates = s.exec(select(Job).where(Job.status.in_(ACTIVE_FOR_MATCH + ["rejected", "closed"]))).all()
    companies = {c.id: c for c in s.exec(select(Company)).all()}
    # 2. The LLM picked a tracked job, and the company agrees.
    jid = int(cls.get("matched_job_id") or 0)
    if jid:
        job = s.get(Job, jid)
        if job and job.company_id in companies and _company_matches(companies[job.company_id], cls.get("company", ""), e.from_domain):
            return job, "llm"
    # 3. Company by domain or name, then best title.
    same_company = [
        j for j in candidates
        if j.company_id in companies and _company_matches(companies[j.company_id], cls.get("company", ""), e.from_domain)
    ]
    if not same_company:
        return None, None
    if len(same_company) == 1:
        return same_company[0], "company"
    role = cls.get("role_title") or e.subject
    best = max(same_company, key=lambda j: _similar(j.title, role))
    if _similar(best.title, role) >= 0.6:
        return best, "company+title"
    applied = [j for j in same_company if j.status in APPLIED_OR_LATER]
    if len(applied) == 1:
        return applied[0], "company+applied"
    return None, None


# ---------- applying the result ----------

def _ensure_application(s: Session, job: Job, e: parse.ParsedEmail) -> None:
    has_app = s.exec(select(Application).where(Application.job_id == job.id)).first()
    if has_app:
        return
    s.add(Application(job_id=job.id, applied_at=e.date, channel="unknown",
                      notes="Created from a confirmation email. Add which resume / cover letter you sent."))
    add_event(s, job, "application", "Application recorded from confirmation email", source="gmail", at=e.date)


def _add_contact(s: Session, job: Job, cls: dict[str, Any]) -> None:
    email = (cls.get("contact_email") or "").strip().lower()
    name = (cls.get("contact_name") or "").strip()
    if not (email or name):
        return
    q = select(Contact).where(Contact.job_id == job.id)
    q = q.where(Contact.email == email) if email else q.where(Contact.name == name)
    if s.exec(q).first():
        return
    s.add(Contact(job_id=job.id, name=name or None, email=email or None, role=cls.get("contact_role") or None))


def apply_to_job(s: Session, job: Job, row: Email, e: parse.ParsedEmail, cls: dict[str, Any], result: SyncResult) -> None:
    cat = cls["category"]
    data = {k: cls.get(k) for k in ("next_step", "deadline_or_datetime") if cls.get(k)}
    label = cat.replace("_", " ")
    add_event(s, job, "email", f"{label.capitalize()}: {cls.get('summary') or e.subject}",
              source="gmail", data=data, email_id=row.id, at=e.date)
    target = CATEGORY_STATUS.get(cat)
    if target:
        if target != "rejected" and job.status in ("discovered", "shortlisted", "tailored"):
            _ensure_application(s, job, e)
        if cat == "application_received" and job.status in ("discovered", "shortlisted", "tailored"):
            set_status(s, job, "applied", source="gmail", reason="confirmation email", email_id=row.id, at=e.date)
        if set_status(s, job, target, source="gmail", reason=e.subject[:120], email_id=row.id, at=e.date):
            result.status_changes += 1
    _add_contact(s, job, cls)
    # A reply counts as activity, so a "ghosted" job comes back to life only through set_status above.
    job.last_activity_at = max(aware(job.last_activity_at), e.date)
    s.add(job)


def create_job_from_email(s: Session, e: parse.ParsedEmail, cls: dict[str, Any]) -> Job:
    """The user applied outside the tracker: make the job from the confirmation email."""
    company = get_or_create_company(s, cls.get("company") or e.from_name or e.from_domain)
    if not company.domain and not any(parse.domain_matches(e.from_domain, d) for d in parse.ATS_DOMAINS):
        company.domain = e.from_domain
    p = Posting(source="email", company=company.name, title=cls.get("role_title") or e.subject[:120],
                external_id=f"thread-{e.thread_id}")
    job, _ = upsert_posting(s, p, company)
    return job


def handle_alert(s: Session, e: parse.ParsedEmail, cls: dict[str, Any], result: SyncResult) -> None:
    for item in cls.get("alert_jobs") or []:
        if not item.get("title") or not item.get("company"):
            continue
        ids = parse.linkedin_job_ids(item.get("url", ""))
        url = f"https://www.linkedin.com/jobs/view/{ids[0]}/" if ids else (item.get("url") or None)
        p = Posting(source="linkedin_alert", company=item["company"], title=item["title"],
                    location=item.get("location") or None, url=url,
                    external_id=ids[0] if ids else None)
        company = get_or_create_company(s, p.company)
        _, created = upsert_posting(s, p, company)
        result.new_jobs += int(created)


# ---------- main loop ----------

def _tracked_for_prompt(s: Session) -> list[tuple[int, str, str, str]]:
    rows = s.exec(
        select(Job, Company).where(Job.company_id == Company.id, Job.status.in_(ACTIVE_FOR_MATCH))
        .order_by(Job.last_activity_at.desc()).limit(150)
    ).all()
    return [(j.id, c.name, j.title, j.status) for j, c in rows]


def process_email(e: parse.ParsedEmail, result: SyncResult) -> None:
    with db.session() as s:
        tracked = _tracked_for_prompt(s)
    cls = classify(e, tracked)
    result.classified += 1
    with db.session() as s:
        row = s.exec(select(Email).where(Email.gmail_id == e.gmail_id)).first() or Email(
            gmail_id=e.gmail_id, thread_id=e.thread_id, from_addr=e.from_addr, date=e.date)
        row.from_name, row.to_addr, row.subject = e.from_name, e.to_addr, e.subject
        row.snippet, row.body_text = e.snippet, e.body_text
        row.category, row.classification, row.processed_at = cls["category"], cls, utcnow()
        s.add(row)
        s.flush()
        cat = cls["category"]
        if cat == "other":
            row.ignored = True
        elif cat == "job_alert":
            handle_alert(s, e, cls, result)
            row.ignored = True
        else:
            job, method = match_job(s, e, cls)
            if job is None and cat == "application_received":
                job, method = create_job_from_email(s, e, cls), "created"
                result.new_jobs += 1
            if job is None:
                result.unmatched += 1
            else:
                row.job_id, row.match_method = job.id, method
                result.matched += 1
                apply_to_job(s, job, row, e, cls, result)
        s.add(row)
        s.commit()


def link_email(email_id: int, job_id: int) -> None:
    """The user links an unmatched email to a job by hand: apply its effect now."""
    with db.session() as s:
        row = s.get(Email, email_id)
        job = s.get(Job, job_id)
        row.job_id, row.match_method = job.id, "manual"
        e = parse.ParsedEmail(row.gmail_id, row.thread_id, row.from_addr, row.from_name or "", row.to_addr or "",
                              row.subject, aware(row.date), row.snippet or "", row.body_text or "")
        apply_to_job(s, job, row, e, row.classification or {"category": row.category or "status_update"}, SyncResult())
        s.add(row)
        s.commit()


def sync(max_messages: int = 500) -> SyncResult:
    from app.gmail.auth import service

    result = SyncResult()
    svc = service()
    last = db.kv_get("gmail_last_sync")
    if last:
        since = datetime.fromisoformat(last) - timedelta(days=1)
    else:
        since = utcnow() - timedelta(days=int(config.settings()["gmail"]["initial_days"]))
    started = utcnow()
    with db.session() as s:
        domains = [c.domain for c in s.exec(select(Company).where(Company.domain.is_not(None))).all()]
        known_ids = set(s.exec(select(Email.gmail_id).where(Email.processed_at.is_not(None))).all())
        known_threads = set(s.exec(select(Email.thread_id).where(Email.job_id.is_not(None))).all())
    query = f"after:{int(since.timestamp())} " + parse.gmail_query(domains)
    ids: list[str] = []
    page = None
    while len(ids) < max_messages:
        resp = svc.users().messages().list(userId="me", q=query, maxResults=100, pageToken=page).execute()
        ids += [m["id"] for m in resp.get("messages") or []]
        page = resp.get("nextPageToken")
        if not page:
            break
    new_ids = [i for i in ids if i not in known_ids][:max_messages]
    result.fetched = len(new_ids)
    # Oldest first, so statuses move in the right order.
    parsed = []
    for mid in new_ids:
        try:
            msg = svc.users().messages().get(userId="me", id=mid, format="full").execute()
            parsed.append(parse.parse_message(msg))
        except Exception as ex:  # noqa: BLE001
            result.errors.append(f"fetch {mid}: {ex}")
    parsed.sort(key=lambda e: e.date)
    for e in parsed:
        if not parse.is_candidate(e, domains, known_threads):
            continue
        result.candidates += 1
        try:
            process_email(e, result)
            known_threads.add(e.thread_id)
        except Exception as ex:  # noqa: BLE001 - keep going; the email is retried next sync
            log.exception("email %s failed", e.gmail_id)
            result.errors.append(f"{e.subject[:60]}: {ex}")
    db.kv_set("gmail_last_sync", started.isoformat())
    db.kv_set("gmail_last_result", f"{result.candidates} relevant, {result.matched} matched, "
                                   f"{result.status_changes} status changes, {result.unmatched} unmatched")
    return result


__all__ = ["sync", "process_email", "match_job", "link_email", "LABELS"]
