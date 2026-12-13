"""Application status rules and the single place that changes a job's status."""
from __future__ import annotations

from typing import Optional

from sqlmodel import Session

from app.models import Event, Job, utcnow

# Pipeline order. A higher rank is further along.
PIPELINE = [
    "discovered",
    "shortlisted",
    "tailored",
    "applied",
    "acknowledged",
    "assessment",
    "interview",
    "offer",
]
TERMINAL = ["rejected", "ghosted", "closed", "dismissed", "withdrawn"]
ALL = PIPELINE + TERMINAL
RANK = {s: i for i, s in enumerate(PIPELINE)}

LABELS = {
    "discovered": "Discovered",
    "shortlisted": "Shortlisted",
    "tailored": "Tailored",
    "applied": "Applied",
    "acknowledged": "Acknowledged",
    "assessment": "Assessment",
    "interview": "Interview",
    "offer": "Offer",
    "rejected": "Rejected",
    "ghosted": "Ghosted",
    "closed": "Posting closed",
    "dismissed": "Dismissed",
    "withdrawn": "Withdrawn",
}

# Statuses at or after "applied": the user has sent an application.
APPLIED_OR_LATER = {"applied", "acknowledged", "assessment", "interview", "offer", "rejected", "ghosted"}


def can_auto_transition(current: str, target: str) -> bool:
    """Rules for automatic changes (Gmail or system). Manual changes are always allowed.

    - Move forward in the pipeline only.
    - "rejected" is allowed from any active status at or after "applied".
    - "ghosted" is allowed only from "applied" or "acknowledged".
    - "closed" is allowed only before the user applied.
    - "acknowledged/assessment/interview/offer" from "ghosted" is allowed (they replied late).
    - Never move out of rejected / dismissed / withdrawn / closed automatically.
    """
    if current == target or target not in ALL:
        return False
    if current in ("rejected", "dismissed", "withdrawn", "closed"):
        return False
    if target == "rejected":
        return current in APPLIED_OR_LATER
    if target == "ghosted":
        return current in ("applied", "acknowledged")
    if target == "closed":
        return current in ("discovered", "shortlisted", "tailored")
    if target in ("dismissed", "withdrawn"):
        return False
    if current == "ghosted":
        return RANK[target] > RANK["applied"]
    return RANK[target] > RANK[current]


def set_status(
    s: Session,
    job: Job,
    target: str,
    *,
    source: str = "manual",
    reason: Optional[str] = None,
    email_id: Optional[int] = None,
    force: bool = False,
    at=None,
) -> bool:
    """Change the status and write a timeline event. Return True when the status changed."""
    if target not in ALL:
        raise ValueError(f"unknown status {target!r}")
    if job.status == target:
        return False
    if source != "manual" and not force and not can_auto_transition(job.status, target):
        return False
    old = job.status
    job.status = target
    job.status_changed_at = at or utcnow()
    job.last_activity_at = job.status_changed_at
    s.add(job)
    summary = f"{LABELS.get(old, old)} → {LABELS[target]}"
    if reason:
        summary += f": {reason}"
    s.add(
        Event(
            job_id=job.id,
            type="status_change",
            source=source,
            summary=summary,
            data={"from": old, "to": target},
            email_id=email_id,
            at=job.status_changed_at,
        )
    )
    return True


def add_event(
    s: Session,
    job: Job,
    type_: str,
    summary: str,
    *,
    source: str = "manual",
    data: Optional[dict] = None,
    email_id: Optional[int] = None,
    at=None,
) -> Event:
    ev = Event(
        job_id=job.id,
        type=type_,
        source=source,
        summary=summary,
        data=data or {},
        email_id=email_id,
        at=at or utcnow(),
    )
    job.last_activity_at = utcnow()
    s.add(job)
    s.add(ev)
    return ev
