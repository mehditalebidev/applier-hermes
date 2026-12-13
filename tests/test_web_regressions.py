"""UI route regressions: isolated SQLite, no scheduler or external workers."""
import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app import config, db
from app.main import app
from app.models import ApplyRun, Document, Job


def client():
    # Do not enter the lifespan (scheduler/browser recovery).
    return TestClient(app, base_url="http://127.0.0.1:8766", client=("127.0.0.1", 45000),
                      follow_redirects=False, raise_server_exceptions=False)


def seed_job(**kwargs):
    with db.session() as s:
        job = Job(title="UI regression", dedupe_key="ui-regression", url="https://jobs.example.test/42", **kwargs)
        s.add(job)
        s.commit()
        return job.id


def test_autoapply_reuses_previous_failed_attempt_instead_of_starting_again(monkeypatch):
    from app.apply import engine

    jid = seed_job()
    with db.session() as s:
        run = ApplyRun(job_id=jid, status="failed")
        s.add(run)
        s.commit()
        rid = run.id
    calls = []
    monkeypatch.setattr(engine, "start", lambda jid: calls.append(jid) or 999)
    response = client().post(f"/jobs/{jid}/autoapply")
    assert response.status_code == 303
    assert response.headers["location"] == f"/apply/{rid}"
    assert calls == []


@pytest.mark.parametrize("path", ["/", "/profile", "/jobs", "/board", "/apply"])
def test_ui_pages_render_with_sample_profile(path):
    response = client().get(path)
    assert response.status_code == 200, response.text


def test_job_page_renders():
    jid = seed_job()
    response = client().get(f"/jobs/{jid}")
    assert response.status_code == 200, response.text


def test_invalid_job_status_is_actionable_400_not_500():
    jid = seed_job()
    response = client().post(f"/jobs/{jid}/status", data={"status": "typo"})
    assert response.status_code == 400
    assert "status" in response.text.lower()
    with db.session() as s:
        assert s.get(Job, jid).status == "discovered"


def test_ui_errors_are_escaped_html_with_recovery_links():
    jid = seed_job()
    response = client().post(f"/jobs/{jid}/status", data={"status": "<script>alert(1)</script>"})
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("text/html")
    assert "&lt;script&gt;" in response.text
    assert "<script>alert(1)</script>" not in response.text
    assert f'href="/jobs/{jid}"' in response.text


def test_missing_required_form_field_has_html_error():
    jid = seed_job()
    response = client().post(f"/jobs/{jid}/status", data={})
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("text/html")
    assert "status" in response.text.lower()


@pytest.mark.parametrize("form, expected", [
    ({"applied_at": "not-a-date"}, "date"),
    ({"resume_doc_id": "not-an-id"}, "document"),
    ({"cover_doc_id": "-1"}, "document"),
    ({"personal_json": "[]"}, "object"),
    ({"answers_json": "null"}, "object"),
])
def test_invalid_record_application_input_does_not_create_application(form, expected):
    from app.models import Application

    jid = seed_job()
    response = client().post(f"/jobs/{jid}/apply", data=form)
    assert response.status_code == 400
    assert expected in response.text.lower()
    with db.session() as s:
        assert s.exec(select(Application)).all() == []
        assert s.get(Job, jid).status == "discovered"


def seed_document(jid, **kwargs):
    with db.session() as s:
        doc = Document(job_id=jid, kind="resume", **kwargs)
        s.add(doc)
        s.commit()
        return doc.id


@pytest.mark.parametrize("suffix", ["pdf", "pdf?download=1", "view", "raw"])
def test_pdf_unavailable_explains_render_failure(suffix):
    did = seed_document(seed_job(), render_error="No LaTeX engine found. Install tectonic.")
    response = client().get(f"/docs/{did}/{suffix}")
    assert response.status_code == 409
    assert "Install tectonic" in response.text
    assert f'href="/docs/{did}/edit"' in response.text


def test_document_rerender_context_failure_is_saved_and_shown(monkeypatch):
    from app.tracker import documents

    did = seed_document(seed_job())
    def fail(*args):
        raise ValueError("Invalid profile experience: missing id")
    monkeypatch.setattr(documents, "render", fail)
    response = client().post(f"/docs/{did}/rerender")
    assert response.status_code == 422
    assert "missing id" in response.text
    with db.session() as s:
        assert "missing id" in s.get(Document, did).render_error


@pytest.mark.parametrize("action", ["score", "tailor", "apply"])
def test_job_actions_require_existing_job(action, monkeypatch):
    from app import services

    calls = []
    monkeypatch.setattr(services, "score_async", lambda jid: calls.append(jid))
    monkeypatch.setattr(services, "tailor_async", lambda jid: calls.append(jid))
    monkeypatch.setattr(services, "record_application", lambda *a, **k: calls.append(a))
    response = client().post(f"/jobs/999/{action}")
    assert response.status_code == 404
    assert calls == []


def test_score_refuses_overlap_with_tailoring(monkeypatch):
    from app import services

    jid = seed_job(task_state="tailoring")
    calls = []
    monkeypatch.setattr(services, "score_async", lambda jid: calls.append(jid))
    response = client().post(f"/jobs/{jid}/score")
    assert response.status_code == 409
    assert calls == []


@pytest.mark.parametrize("status, phase, command", [
    ("queued", "fill", "submit"),
    ("needs_user", "fill", "submit"),
    ("review", "fill", "continue"),
    ("needs_user", "submit", "continue"),
    ("needs_user", "submit", "cancel"),
    ("submitted", "submit", "manual_done"),
    ("review", "fill", "not_sent"),
])
def test_apply_commands_reject_wrong_state(status, phase, command, monkeypatch):
    from app.apply import engine

    jid = seed_job()
    with db.session() as s:
        run = ApplyRun(job_id=jid, status=status, phase=phase)
        s.add(run)
        s.commit()
        rid = run.id
    calls = []
    monkeypatch.setattr(engine, "command", lambda *a: calls.append(a))
    response = client().post(f"/apply/{rid}/{command}")
    assert response.status_code == 409
    assert calls == []


def test_apply_command_reports_engine_refusal(monkeypatch):
    from app.apply import engine

    jid = seed_job()
    with db.session() as s:
        run = ApplyRun(job_id=jid, status="review")
        s.add(run)
        s.commit()
        rid = run.id
    monkeypatch.setattr(engine, "command", lambda *a: False)
    response = client().post(f"/apply/{rid}/submit")
    assert response.status_code == 409
    assert "changed" in response.text.lower()


def test_invalid_profile_yaml_has_actionable_html(monkeypatch):
    import yaml
    from app.web import routes

    def fail():
        raise yaml.YAMLError("mapping values are not allowed here")
    monkeypatch.setattr(routes.prof, "load", fail)
    response = client().get("/profile")
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/html")
    assert "yaml" in response.text.lower()
    assert "config" in response.text.lower()


def test_unexpected_render_error_has_safe_html_not_blank_500(monkeypatch, tmp_path):
    from app.web import routes

    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF")
    did = seed_document(seed_job(), pdf_path=str(pdf))
    def fail(*a, **k):
        raise RuntimeError("secret-token=must-not-be-shown")
    monkeypatch.setattr(routes.templates, "TemplateResponse", fail)
    response = client().get(f"/docs/{did}/view")
    assert response.status_code == 500
    assert response.headers["content-type"].startswith("text/html")
    assert "server log" in response.text.lower()
    assert "must-not-be-shown" not in response.text
    assert f'href="/docs/{did}/edit"' in response.text


def test_job_list_retains_company_filter_in_template_context():
    response = client().get("/jobs?company=12")
    assert response.status_code == 200
    assert response.context.get("company") == 12

