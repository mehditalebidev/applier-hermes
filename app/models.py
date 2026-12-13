"""Database tables."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import JSON, Column, Text
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    """Timezone-aware UTC time (sqlmodel requires aware datetimes)."""
    return datetime.now(timezone.utc)


def aware(dt: Optional[datetime]) -> Optional[datetime]:
    """Make a datetime UTC-aware (values read back from SQLite may be naive)."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Company(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)
    domain: Optional[str] = None           # e.g. "stripe.com", used to match emails
    ats: str = "none"                      # greenhouse | lever | ashby | none
    ats_slug: Optional[str] = None
    careers_url: Optional[str] = None
    watch: bool = True
    last_fetched_at: Optional[datetime] = None
    notes: Optional[str] = Field(default=None, sa_column=Column(Text))


class Job(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    company_id: Optional[int] = Field(default=None, foreign_key="company.id", index=True)
    title: str
    location: Optional[str] = None
    remote: bool = False
    url: Optional[str] = None
    source: str = "manual"                 # greenhouse | lever | ashby | manual | linkedin_alert
    external_id: Optional[str] = Field(default=None, index=True)
    dedupe_key: str = Field(index=True, unique=True)
    description_md: Optional[str] = Field(default=None, sa_column=Column(Text))
    salary: Optional[str] = None
    department: Optional[str] = None
    posted_at: Optional[datetime] = None   # when the employer opened the posting (if known)
    first_seen_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow)
    closed_at: Optional[datetime] = None   # posting no longer on the board
    score: Optional[float] = None          # 1..5
    score_summary: Optional[str] = Field(default=None, sa_column=Column(Text))
    score_reasons: list[Any] = Field(default_factory=list, sa_column=Column(JSON))
    gaps: list[Any] = Field(default_factory=list, sa_column=Column(JSON))
    status: str = Field(default="discovered", index=True)
    status_changed_at: datetime = Field(default_factory=utcnow)
    last_activity_at: datetime = Field(default_factory=utcnow)
    notes: Optional[str] = Field(default=None, sa_column=Column(Text))
    task_state: Optional[str] = None       # running background LLM task: "scoring" / "tailoring" / error text


class Document(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    kind: str                              # resume | cover_letter
    version: int = 1
    content: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    tex_path: Optional[str] = None
    pdf_path: Optional[str] = None
    render_error: Optional[str] = Field(default=None, sa_column=Column(Text))
    verified: Optional[bool] = None
    verify_notes: list[Any] = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)


class Application(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    applied_at: datetime = Field(default_factory=utcnow)
    channel: str = "company_site"          # company_site | email | referral | linkedin | other
    apply_url: Optional[str] = None
    resume_doc_id: Optional[int] = Field(default=None, foreign_key="document.id")
    cover_doc_id: Optional[int] = Field(default=None, foreign_key="document.id")
    personal_info: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    answers: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    notes: Optional[str] = Field(default=None, sa_column=Column(Text))


class Event(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    at: datetime = Field(default_factory=utcnow, index=True)
    type: str                              # status_change | email | note | document | application | interview
    source: str = "manual"                 # manual | gmail | system
    summary: str = Field(sa_column=Column(Text))
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    email_id: Optional[int] = Field(default=None, foreign_key="email.id")


class Email(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    gmail_id: str = Field(index=True, unique=True)
    thread_id: str = Field(index=True)
    from_addr: str
    from_name: Optional[str] = None
    to_addr: Optional[str] = None
    subject: str = ""
    date: datetime
    snippet: Optional[str] = Field(default=None, sa_column=Column(Text))
    body_text: Optional[str] = Field(default=None, sa_column=Column(Text))
    job_id: Optional[int] = Field(default=None, foreign_key="job.id", index=True)
    match_method: Optional[str] = None     # thread | company+title | company | manual
    category: Optional[str] = None
    classification: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    processed_at: Optional[datetime] = None
    ignored: bool = False


class Contact(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    name: Optional[str] = None
    email: Optional[str] = None
    role: Optional[str] = None


class KV(SQLModel, table=True):
    """Small key/value store (Gmail historyId, last run times)."""
    key: str = Field(primary_key=True)
    value: str


class ApplyRun(SQLModel, table=True):
    """One automatic application attempt: the bot fills the form, the user reviews, then it submits."""
    id: Optional[int] = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    # queued | preparing | opening | filling | needs_user | review | submitting | submitted | drafted | failed | cancelled
    status: str = Field(default="queued", index=True)
    phase: str = "fill"                    # fill | submit (what "Continue" resumes)
    site: Optional[str] = None             # greenhouse | lever | ashby | workday | email | generic …
    start_url: Optional[str] = None
    current_url: Optional[str] = None
    step: int = 0
    message: Optional[str] = Field(default=None, sa_column=Column(Text))
    reason: Optional[str] = None           # why it waits: captcha | login | questions | errors | verify_email | no_form
    fields: list[Any] = Field(default_factory=list, sa_column=Column(JSON))
    log: list[Any] = Field(default_factory=list, sa_column=Column(JSON))
    screenshot: Optional[str] = None
    resume_doc_id: Optional[int] = Field(default=None, foreign_key="document.id")
    cover_doc_id: Optional[int] = Field(default=None, foreign_key="document.id")
    application_id: Optional[int] = Field(default=None, foreign_key="application.id")
    auto_submit: bool = False
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    submitted_at: Optional[datetime] = None
