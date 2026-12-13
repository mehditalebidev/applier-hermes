import time
from pathlib import Path

import pytest

from app import config, db
from app.apply import accounts, dom, sites
from app.models import ApplyRun, Company, Document, Job

FORM = Path(__file__).parent / "fixtures" / "forms" / "apply.html"


def test_best_option():
    opts = ["Select…", "Germany +49", "Austria +43", "I prefer not to answer"]
    assert dom.best_option(opts, "Germany") == 1
    assert dom.best_option(opts, "germany +49") == 1
    assert dom.best_option(opts, "Prefer not to answer") == 3
    assert dom.best_option(opts, "Brazil") is None


def test_sites_and_start_urls():
    assert sites.detect("https://job-boards.eu.greenhouse.io/isar/jobs/1") == "greenhouse"
    assert sites.detect("https://nvidia.wd5.myworkdayjobs.com/x/job/y") == "workday"
    assert sites.detect("https://acme.jobs.personio.de/job/123") == "personio"
    assert sites.detect("https://example.com/careers") == "generic"
    job = Job(title="x", dedupe_key="k", source="ashby", external_id="abc", url="https://jobs.ashbyhq.com/acme/abc")
    assert sites.start_url(job, Company(name="Acme", ats_slug="acme")) == "https://jobs.ashbyhq.com/acme/abc/application"
    job = Job(title="x", dedupe_key="k2", source="greenhouse", external_id="42", url="https://acme.com/jobs?gh_jid=42")
    assert sites.start_url(job, Company(name="Acme", ats_slug="acme")) == "https://job-boards.greenhouse.io/acme/jobs/42"


def test_contact_from_description():
    text = ("Bitte senden Sie Ihre Bewerbung an karriere@acme-gmbh.de. Datenschutz: datenschutz@acme-gmbh.de. "
            "Mehr unter https://acme-gmbh.de/karriere/backend und https://www.arbeitsagentur.de/x")
    c = sites.contact_from_description(text)
    assert c["emails"] == ["karriere@acme-gmbh.de"]
    assert c["links"] == ["https://acme-gmbh.de/karriere/backend"]


def test_authentication_is_human_only():
    assert all(not hasattr(accounts, name) for name in ('get_password', 'set_password', 'new_password'))
    for key in ('create_accounts', 'auto_accept_terms'):
        assert config.DEFAULT_SETTINGS['apply'][key] is False
        assert config.settings()['apply'][key] is False


def test_email_application_file(tmp_path, monkeypatch):
    from app.apply import email_apply

    monkeypatch.setattr(config, "DOCS_DIR", tmp_path)
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    with db.session() as s:
        c = Company(name="Acme")
        s.add(c)
        s.flush()
        j = Job(company_id=c.id, title="Backend Entwickler", dedupe_key="t", description_md="Wir suchen für unser Team " * 10)
        s.add(j)
        s.flush()
        r = Document(job_id=j.id, kind="resume", pdf_path=str(pdf))
        cl = Document(job_id=j.id, kind="cover_letter", pdf_path=str(pdf),
                      content={"cover_letter": {"greeting": "Sehr geehrte Damen und Herren,", "paragraphs": ["Absatz eins."], "closing": "Viele Grüße"}})
        s.add(r)
        s.add(cl)
        s.flush()
        run = ApplyRun(job_id=j.id, resume_doc_id=r.id, cover_doc_id=cl.id)
        s.add(run)
        s.commit()
        run_id = run.id
    msg, path = email_apply.build(run_id, "jobs@acme.de")
    assert path.exists() and msg["To"] == "jobs@acme.de"
    assert msg["Subject"].startswith("Bewerbung als Backend Entwickler")
    assert "Absatz eins." in msg.get_body(("plain",)).get_content()
    assert len(list(msg.iter_attachments())) == 2


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_ok(), reason="Playwright Chromium is not installed")
def test_engine_end_to_end_on_local_form(tmp_path, monkeypatch, request):
    """Open → Apply → fill page 1 → Next → page 2 → review → submit → confirmation → Application."""
    from app.apply import answer, engine

    monkeypatch.setenv("JT_APPLY_HEADLESS", "1")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(answer, "LEARNED_PATH", tmp_path / "learned.yaml")
    canned = {
        "First name": "Alex", "Last name": "Example", "Email": "alex@example.com", "Country": "Germany",
        "Resume/CV": "resume", "Cover letter": "cover_letter",
        "How many years of professional backend experience do you have?": "5-7 years",
        "Which work model do you prefer?": "Hybrid", "Do you need visa sponsorship to work in Germany?": "No",
        "Why do you want to work at Acme?": "I build backend services.", "Gender (voluntary)": "I prefer not to answer",
        "I have read the privacy policy": "yes", "Keep me in the talent pool": "no",
        "Expected yearly gross salary (EUR)": "75000", "Notice period": "3 months",
    }

    def fake_decide(fields, job, company, cover_doc=None, p=None):
        out = []
        for f in fields:
            for k, v in canned.items():
                if (f.get("label") or "").startswith(k):
                    out.append({"id": f["id"], "value": v, "source": "answers", "confident": True})
                    break
        return {"answers": out, "unanswered": []}

    monkeypatch.setattr(answer, "decide", fake_decide)
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    with db.session() as s:
        c = Company(name="Acme")
        s.add(c)
        s.flush()
        j = Job(company_id=c.id, title="Backend Engineer", dedupe_key="e2e", url=FORM.as_uri() + "?nolicence")
        s.add(j)
        s.flush()
        for kind in ("resume", "cover_letter"):
            s.add(Document(job_id=j.id, kind=kind, pdf_path=str(pdf)))
        s.commit()
        job_id = j.id
    worker = engine.Worker()
    monkeypatch.setattr(engine, "WORKER", worker)
    run_id = engine.start(job_id)
    # Teardown must finish on the Playwright owner thread before isolated_db is
    # replaced by the next test. Queuing cancel and returning raced the next DB.
    import threading
    stopped = threading.Event()
    def close_browser(_):
        try:
            if worker.ctx is not None:
                worker.ctx.close()
            if worker.pw is not None:
                worker.pw.stop()
        finally:
            stopped.set()
    worker._cmd_test_cleanup = close_browser
    def cleanup():
        worker.send('test_cleanup', run_id)
        assert stopped.wait(timeout=20), 'Browser fixture teardown timed out'
    request.addfinalizer(cleanup)

    def wait_for(states, timeout=90):
        end = time.time() + timeout
        while time.time() < end:
            with db.session() as s:
                run = s.get(ApplyRun, run_id)
            if run.status in states:
                return run
            time.sleep(0.3)
        raise AssertionError(f"run stuck in {run.status}: {run.message}")

    run = wait_for(("review", "needs_user", "failed"))
    assert run.status == "review", run.message
    labels = {r["label"]: r for r in run.fields if "label" in r}
    assert labels["Country*"]["filled"] and labels["Notice period*"]["filled"]
    engine.command(run_id, "submit")
    run = wait_for(("submitted", "needs_user", "failed"))
    assert run.status == "submitted", run.message
    with db.session() as s:
        assert s.get(Job, job_id).status == "applied"



def test_apply_pages_render():
    from fastapi.testclient import TestClient

    from app.web.routes import router
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(router)
    with db.session() as s:
        c = Company(name="Acme")
        s.add(c)
        s.flush()
        j = Job(company_id=c.id, title="Backend Engineer", dedupe_key="ui")
        s.add(j)
        s.flush()
        run = ApplyRun(job_id=j.id, status="review", site="greenhouse", message="The form is filled.",
                       fields=[{"step": 1, "label": "Email*", "kind": "email", "required": True, "value": "a@b.c",
                                "source": "profile", "confident": True, "filled": True, "error": None},
                               {"step": 1, "label": "Licence?", "kind": "text", "required": True, "value": None,
                                "source": None, "confident": False, "filled": False, "error": None, "question": "not in profile"},
                               {"final": {"Email*": "a@b.c"}}],
                       log=[{"at": "2026-11-26T10:00:00", "text": "Opened"}])
        s.add(run)
        s.commit()
        rid, jid = run.id, j.id
    client = TestClient(app)
    page = client.get(f"/apply/{rid}")
    assert page.status_code == 200 and "Submit application" in page.text and "left for you" in page.text
    assert client.get(f"/apply/{rid}/panel").status_code == 200
    assert client.get("/apply").status_code == 200
    assert client.get(f"/jobs/{jid}").status_code == 200
