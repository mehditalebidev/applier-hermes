import base64
from datetime import datetime, timezone

from sqlmodel import select

from app import db
from app.gmail import parse, sync
from app.models import Application, Company, Contact, Email, Event, Job


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def make_msg(mid="m1", thread="t1", frm="Acme Recruiting <no-reply@greenhouse.io>", subject="Thank you for applying to Acme",
             body="We received your application for Backend Engineer.", date="Mon, 23 Nov 2026 10:00:00 +0100"):
    return {
        "id": mid, "threadId": thread, "snippet": body[:50], "internalDate": "0",
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [{"name": "From", "value": frm}, {"name": "Subject", "value": subject},
                        {"name": "Date", "value": date}, {"name": "To", "value": "me@example.com"}],
            "parts": [{"mimeType": "text/plain", "body": {"data": _b64(body)}},
                      {"mimeType": "text/html", "body": {"data": _b64(f"<p>{body}</p>")}}],
        },
    }


def test_parse_and_prefilter():
    e = parse.parse_message(make_msg())
    assert e.from_addr == "no-reply@greenhouse.io" and e.from_domain == "greenhouse.io"
    assert "Backend Engineer" in e.body_text and e.date.tzinfo is not None
    assert parse.is_candidate(e, [], set())
    news = parse.parse_message(make_msg(frm="news@shop.com", subject="Black Friday deals", body="Buy now"))
    assert not parse.is_candidate(news, [], set())
    assert parse.is_candidate(news, ["shop.com"], set())  # tracked company domain


def test_linkedin_ids():
    text = "https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=x and https://www.linkedin.com/jobs/view/4012345678"
    assert parse.linkedin_job_ids(text) == ["4012345678"]


def _seed():
    with db.session() as s:
        c = Company(name="Acme", domain="acme.com")
        s.add(c)
        s.flush()
        j1 = Job(company_id=c.id, title="Backend Engineer", dedupe_key="a1", status="tailored")
        j2 = Job(company_id=c.id, title="Data Engineer", dedupe_key="a2", status="applied")
        s.add(j1)
        s.add(j2)
        s.commit()
        return j1.id, j2.id


def _cls(**kw):
    base = {"category": "application_received", "company": "Acme", "role_title": "Backend Engineer", "matched_job_id": 0,
            "summary": "Application received", "next_step": "", "deadline_or_datetime": "", "contact_name": "",
            "contact_email": "", "contact_role": "", "alert_jobs": []}
    return {**base, **kw}


def test_confirmation_then_interview_then_thread(monkeypatch):
    j1, _ = _seed()
    replies = iter([
        _cls(),
        _cls(category="interview_invite", summary="Invite to first interview", contact_name="Jane Doe",
             contact_email="jane@acme.com", contact_role="Recruiter", deadline_or_datetime="2026-12-01T10:00"),
    ])
    monkeypatch.setattr(sync, "classify", lambda e, tracked: next(replies))
    res = sync.SyncResult()
    sync.process_email(parse.parse_message(make_msg()), res)
    sync.process_email(parse.parse_message(make_msg(mid="m2", frm="Jane <jane@acme.com>", subject="Re: next steps",
                                                    body="Let's talk", date="Tue, 24 Nov 2026 10:00:00 +0100")), res)
    with db.session() as s:
        job = s.get(Job, j1)
        assert job.status == "interview"
        statuses = [e.data.get("to") for e in s.exec(select(Event).where(Event.job_id == j1, Event.type == "status_change"))]
        assert statuses == ["applied", "acknowledged", "interview"]
        assert s.exec(select(Application).where(Application.job_id == j1)).first() is not None
        assert s.exec(select(Contact).where(Contact.job_id == j1)).one().email == "jane@acme.com"
        methods = {e.gmail_id: e.match_method for e in s.exec(select(Email))}
        assert methods == {"m1": "company+title", "m2": "thread"}
    assert res.matched == 2 and res.status_changes >= 2


def test_rejection_same_thread_and_unmatched(monkeypatch):
    _, j2 = _seed()
    replies = iter([
        _cls(category="status_update", role_title="Data Engineer", summary="Still reviewing"),
        _cls(category="rejection", role_title="", summary="Rejected"),
        _cls(category="interview_invite", company="Globex", role_title="SRE"),
    ])
    monkeypatch.setattr(sync, "classify", lambda e, tracked: next(replies))
    res = sync.SyncResult()
    sync.process_email(parse.parse_message(make_msg(mid="x1", thread="T", subject="Your application")), res)
    sync.process_email(parse.parse_message(make_msg(mid="x2", thread="T", subject="Update", body="Unfortunately...")), res)
    sync.process_email(parse.parse_message(make_msg(mid="x3", thread="Z", frm="hr@globex.com", subject="Interview")), res)
    with db.session() as s:
        assert s.get(Job, j2).status == "rejected"
        methods = {e.gmail_id: e.match_method for e in s.exec(select(Email))}
        assert methods["x2"] == "thread" and methods["x3"] is None
    assert res.unmatched == 1


def test_unknown_confirmation_creates_job(monkeypatch):
    monkeypatch.setattr(sync, "classify", lambda e, tracked: _cls(company="Initech", role_title="Platform Engineer"))
    res = sync.SyncResult()
    sync.process_email(parse.parse_message(make_msg(frm="jobs@initech.com")), res)
    with db.session() as s:
        job = s.exec(select(Job)).one()
        assert job.title == "Platform Engineer" and job.status == "acknowledged"
        assert s.get(Company, job.company_id).domain == "initech.com"
    assert res.new_jobs == 1
