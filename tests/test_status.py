from sqlmodel import select

from app import db
from app.models import Event, Job
from app.tracker.status import can_auto_transition, set_status


def test_forward_only():
    assert can_auto_transition("applied", "acknowledged")
    assert can_auto_transition("applied", "interview")
    assert not can_auto_transition("interview", "acknowledged")


def test_rejected_rules():
    assert can_auto_transition("interview", "rejected")
    assert not can_auto_transition("discovered", "rejected")
    assert not can_auto_transition("rejected", "interview")


def test_ghosted_and_late_reply():
    assert can_auto_transition("applied", "ghosted")
    assert not can_auto_transition("interview", "ghosted")
    assert can_auto_transition("ghosted", "interview")


def test_closed_only_before_apply():
    assert can_auto_transition("shortlisted", "closed")
    assert not can_auto_transition("applied", "closed")


def test_set_status_writes_event():
    with db.session() as s:
        job = Job(title="Engineer", dedupe_key="x")
        s.add(job)
        s.commit()
        assert set_status(s, job, "applied", source="manual")
        assert not set_status(s, job, "shortlisted", source="gmail")  # backwards: refused
        assert set_status(s, job, "interview", source="gmail")
        s.commit()
        events = s.exec(select(Event).where(Event.job_id == job.id)).all()
        assert [e.data["to"] for e in events] == ["applied", "interview"]
        assert job.status == "interview"
