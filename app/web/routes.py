"""Web UI routes (server-rendered Jinja2 + a little HTMX)."""
from __future__ import annotations

import json
import logging
from html import escape
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import yaml
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from sqlmodel import func, or_, select

from app import config, db, jobs_runner, services
from app import profile as prof
from app.discovery.base import FetchError
from app.models import Application, Company, Contact, Document, Email, Event, Job, aware, utcnow
from app.tracker import documents
from app.tracker.status import ALL, LABELS, PIPELINE, TERMINAL, set_status, add_event

def _web_error(request: Request, status: int, detail: str, headers=None) -> HTMLResponse:
    # Do not use the normal layout here: it loads the profile/settings/DB, which
    # may themselves be the reason this request failed.
    parts = request.url.path.strip("/").split("/")
    back = "/"
    if len(parts) >= 2 and parts[1].isdigit():
        if parts[0] in ("jobs", "apply"):
            back = f"/{parts[0]}/{parts[1]}"
        elif parts[0] == "docs":
            back = f"/docs/{parts[1]}/edit"
    body = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Action could not be completed · Applier</title><link rel="stylesheet" href="/static/app.css"></head>
<body><main><section class="card" role="alert" data-ui-error>
<h1>Action could not be completed</h1><p style="white-space:pre-wrap;overflow-wrap:anywhere">{escape(detail)}</p>
<p><a class="btn" href="{back}">Back</a> <a class="btn" href="/">Dashboard</a></p>
</section></main></body></html>'''
    return HTMLResponse(body, status_code=status,
                        headers={**(headers or {}), "X-Applier-Error": "true", "Cache-Control": "no-store"})


class WebRoute(APIRoute):
    """Browser errors stay readable; the separate agent API keeps JSON errors."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except HTTPException as exc:
                return _web_error(request, exc.status_code, str(exc.detail), exc.headers)
            except RequestValidationError as exc:
                fields = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
                return _web_error(request, 422, f"Check the form fields: {fields}")
            except yaml.YAMLError:
                logging.getLogger(__name__).exception("Invalid configuration YAML for %s", request.url.path)
                return _web_error(request, 503, "Configuration YAML could not be loaded. Check the profile/settings files in config/ for YAML syntax errors, then retry. Details are in the server log.")
            except Exception:
                logging.getLogger(__name__).exception("Web request failed: %s %s", request.method, request.url.path)
                return _web_error(request, 500, "The page or action could not be completed. Check the server log for the error before retrying. If this was a submission, check the employer portal before trying again; do not submit twice.")

        return handle


router = APIRouter(route_class=WebRoute)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
_md = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable("table")


def _ago(dt: Optional[datetime]) -> str:
    if not dt:
        return "—"
    delta = utcnow() - aware(dt)
    s = int(delta.total_seconds())
    if s < 0:
        s = -s
        for unit, n in (("d", 86400), ("h", 3600), ("min", 60)):
            if s >= n:
                return f"in {s // n} {unit}"
        return "now"
    for unit, n in (("y", 31536000), ("mo", 2592000), ("d", 86400), ("h", 3600), ("min", 60)):
        if s >= n:
            return f"{s // n} {unit} ago"
    return "just now"


def _date(dt: Optional[datetime], fmt: str = "%d %b %Y") -> str:
    return aware(dt).astimezone().strftime(fmt) if dt else "—"


templates.env.filters["ago"] = _ago
templates.env.filters["date"] = _date
templates.env.filters["md"] = lambda text: _md.render(text or "")
templates.env.filters["label"] = lambda s: LABELS.get(s, s)
templates.env.filters["tojson_pretty"] = lambda v: json.dumps(v, indent=2, ensure_ascii=False)
def _llm_label() -> str:
    cfg = config.settings()["llm"]
    if (cfg.get("backend") or "hermes") == "openai":
        return f"{cfg.get('fast_model') or '?'} (direct)"
    provider = cfg.get("provider") or "Hermes main model"
    label = f"{provider} · {cfg['fast_model']}" if cfg.get("fast_model") else provider
    return f"{label} · {cfg['reasoning_effort']}" if cfg.get("reasoning_effort") else label


templates.env.globals["llm_label"] = _llm_label
templates.env.globals["STATUS_LABELS"] = LABELS
templates.env.globals["PIPELINE"] = PIPELINE
templates.env.globals["TERMINAL"] = TERMINAL


def _common(request: Request) -> dict:
    with db.session() as s:
        unmatched = s.exec(
            select(func.count()).select_from(Email).where(Email.job_id.is_(None), Email.ignored == False,  # noqa: E712
                                                          Email.processed_at.is_not(None))
        ).one()
    from app.gmail import auth

    return {
        "request": request,
        "run_discover": jobs_runner.state("discover"),
        "run_gmail": jobs_runner.state("gmail"),
        "gmail_connected": auth.is_authorized(),
        "unmatched_count": unmatched,
        "is_sample_profile": prof.is_sample(),
    }


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    return templates.TemplateResponse(request, name, {**_common(request), **ctx})


def _back(request: Request, fallback: str = "/") -> RedirectResponse:
    return RedirectResponse(request.headers.get("referer") or fallback, status_code=303)


# ---------------- dashboard ----------------

@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    now = utcnow()
    week_ago = now - timedelta(days=7)
    with db.session() as s:
        counts = Counter(s.exec(select(Job.status)).all())
        apps = s.exec(select(Application)).all()
        applied_jobs = {a.job_id for a in apps}
        replied_jobs = set(s.exec(select(Event.job_id).where(Event.source == "gmail", Event.type == "email")).all())
        responded = len(applied_jobs & replied_jobs)
        companies = {c.id: c for c in s.exec(select(Company)).all()}
        recent = s.exec(select(Event).where(Event.type != "discovered").order_by(Event.at.desc()).limit(25)).all()
        recent_jobs = {j.id: j for j in s.exec(select(Job).where(Job.id.in_({e.job_id for e in recent}))).all()}
        upcoming = []
        for ev in s.exec(select(Event).where(Event.type == "email", Event.at >= now - timedelta(days=60))).all():
            when = ev.data.get("deadline_or_datetime") if ev.data else None
            if when:
                try:
                    dt = datetime.fromisoformat(when.replace("Z", "+00:00"))
                    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                if dt >= now - timedelta(days=1):
                    upcoming.append((dt, ev))
        upcoming.sort(key=lambda x: x[0])
        up_jobs = {j.id: j for j in s.exec(select(Job).where(Job.id.in_({e.job_id for _, e in upcoming}))).all()}
        todo_tailored = s.exec(select(Job).where(Job.status == "tailored").order_by(Job.score.desc())).all()
        todo_short = s.exec(select(Job).where(Job.status == "shortlisted").order_by(Job.score.desc()).limit(8)).all()
        new_today = s.exec(select(func.count()).select_from(Job).where(Job.first_seen_at >= now - timedelta(days=1))).one()
        errors = s.exec(select(Job).where(Job.task_state.like("error:%"))).all()
    stats = {
        "applied_week": sum(1 for a in apps if aware(a.applied_at) >= week_ago),
        "applied_total": len(applied_jobs),
        "response_rate": round(100 * responded / len(applied_jobs)) if applied_jobs else None,
        "interviews": counts.get("interview", 0) + counts.get("assessment", 0),
        "offers": counts.get("offer", 0),
        "new_today": new_today,
        "inbox": counts.get("discovered", 0) + counts.get("shortlisted", 0),
    }
    funnel = [(st, counts.get(st, 0)) for st in PIPELINE]
    ends = [(st, counts.get(st, 0)) for st in ("rejected", "ghosted", "closed", "withdrawn")]
    return render(request, "dashboard.html", stats=stats, funnel=funnel, ends=ends, recent=recent,
                  recent_jobs=recent_jobs, companies=companies, upcoming=upcoming[:8], up_jobs=up_jobs,
                  todo_tailored=todo_tailored, todo_short=todo_short, errors=errors)


# ---------------- job-source catalog ----------------

@router.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request):
    from app.discovery.catalog import source_catalog

    automatic, review = source_catalog()
    return render(request, "sources.html", automatic=automatic, review=review)


# ---------------- inbox / list ----------------

SOURCE_LABELS = {
    "greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby", "workday": "Workday",
    "amazon": "Amazon Jobs", "apple": "Apple Jobs", "google": "Google Careers", "arbeitsagentur": "Arbeitsagentur",
    "arbeitnow": "Arbeitnow", "indeed": "Indeed", "glassdoor": "Glassdoor", "linkedin": "LinkedIn",
    "linkedin_alert": "LinkedIn alert", "manual": "Added by hand", "email": "Email",
}


@router.get("/jobs", response_class=HTMLResponse)
def job_list(request: Request, status: str = "inbox", q: str = "", sort: str = "score", company: int = 0, source: str = ""):
    with db.session() as s:
        query = select(Job, Company).join(Company, Job.company_id == Company.id, isouter=True)
        if status == "inbox":
            query = query.where(Job.status.in_(["discovered", "shortlisted"]))
        elif status == "active":
            query = query.where(Job.status.in_(PIPELINE[2:]))
        elif status != "all":
            query = query.where(Job.status == status)
        if q:
            like = f"%{q}%"
            query = query.where(or_(Job.title.ilike(like), Company.name.ilike(like), Job.location.ilike(like)))
        if company:
            query = query.where(Job.company_id == company)
        if source:
            query = query.where(Job.source == source)
        order = {
            "score": (Job.score.desc().nulls_last(), Job.first_seen_at.desc()),
            "new": (Job.first_seen_at.desc(),),
            "posted": (Job.posted_at.desc().nulls_last(),),
            "activity": (Job.last_activity_at.desc(),),
        }.get(sort, (Job.first_seen_at.desc(),))
        rows = s.exec(query.order_by(*order).limit(500)).all()
        counts = Counter(s.exec(select(Job.status)).all())
        sources = Counter(s.exec(select(Job.source)).all())
    return render(request, "jobs.html", rows=rows, status=status, q=q, sort=sort, counts=counts, company=company,
                  source=source, sources=sorted(sources.items(), key=lambda x: -x[1]), source_labels=SOURCE_LABELS)


@router.get("/board", response_class=HTMLResponse)
def board(request: Request, show_closed: int = 0):
    cols = ["shortlisted", "tailored", "applied", "acknowledged", "assessment", "interview", "offer", "rejected", "ghosted"]
    if show_closed:
        cols += ["withdrawn", "closed"]
    with db.session() as s:
        rows = s.exec(
            select(Job, Company).join(Company, Job.company_id == Company.id, isouter=True)
            .where(Job.status.in_(cols)).order_by(Job.last_activity_at.desc())
        ).all()
    grouped: dict[str, list] = {c: [] for c in cols}
    for job, comp in rows:
        grouped[job.status].append((job, comp))
    return render(request, "board.html", cols=cols, grouped=grouped, show_closed=show_closed)


# ---------------- job detail ----------------

def _job_or_404(s, job_id: int) -> Job:
    job = s.get(Job, job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return job


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int):
    with db.session() as s:
        job = _job_or_404(s, job_id)
        company = s.get(Company, job.company_id) if job.company_id else None
        docs = s.exec(select(Document).where(Document.job_id == job_id).order_by(Document.created_at.desc())).all()
        apps = s.exec(select(Application).where(Application.job_id == job_id).order_by(Application.applied_at.desc())).all()
        events = s.exec(select(Event).where(Event.job_id == job_id).order_by(Event.at.desc())).all()
        emails = {e.id: e for e in s.exec(select(Email).where(Email.job_id == job_id)).all()}
        contacts = s.exec(select(Contact).where(Contact.job_id == job_id)).all()
        from app.models import ApplyRun

        runs = s.exec(select(ApplyRun).where(ApplyRun.job_id == job_id).order_by(ApplyRun.created_at.desc())).all()
    resumes = [d for d in docs if d.kind == "resume"]
    covers = [d for d in docs if d.kind == "cover_letter"]
    doc_by_id = {d.id: d for d in docs}
    return render(request, "job.html", job=job, company=company, resumes=resumes, covers=covers, apps=apps,
                  events=events, emails=emails, contacts=contacts, doc_by_id=doc_by_id, runs=runs,
                  personal=prof.personal_snapshot(), answers=prof.answers(), statuses=ALL,
                  now_local=datetime.now().strftime("%Y-%m-%dT%H:%M"))


@router.get("/jobs/{job_id}/task", response_class=HTMLResponse)
def job_task(request: Request, job_id: int):
    """HTMX poll target: shows the running task; tells the page to reload when it ends."""
    with db.session() as s:
        job = _job_or_404(s, job_id)
    if job.task_state and not job.task_state.startswith("error:"):
        return templates.TemplateResponse(request, "_task.html", {"job": job})
    resp = HTMLResponse("")
    resp.headers["HX-Refresh"] = "true"
    return resp


@router.post("/jobs/{job_id}/status")
def job_status(request: Request, job_id: int, status: str = Form(...), reason: str = Form("")):
    if status not in ALL:
        raise HTTPException(400, f"Unknown job status: {status}")
    with db.session() as s:
        job = _job_or_404(s, job_id)
        set_status(s, job, status, source="manual", reason=reason or None)
        s.commit()
    if request.headers.get("HX-Request"):
        return Response(status_code=204)
    return _back(request, f"/jobs/{job_id}")


@router.post("/jobs/{job_id}/score")
def job_score(request: Request, job_id: int):
    from app.agent_api import dispatch_llm

    result = dispatch_llm(job_id, services.score_async)
    if result["accepted"] is False:
        raise HTTPException(409, "Scoring is already running. Wait for the current task to finish.")
    return _back(request, f"/jobs/{job_id}")


@router.post("/jobs/{job_id}/tailor")
def job_tailor(request: Request, job_id: int):
    from app.agent_api import dispatch_llm

    result = dispatch_llm(job_id, services.tailor_async)
    if result["accepted"] is False:
        raise HTTPException(409, "Tailoring is already running. Wait for the current task to finish.")
    return RedirectResponse(f"/jobs/{job_id}#documents", status_code=303)


@router.post("/jobs/{job_id}/clear-error")
def job_clear_error(request: Request, job_id: int):
    with db.session() as s:
        job = _job_or_404(s, job_id)
        job.task_state = None
        s.add(job)
        s.commit()
    return _back(request)


@router.post("/jobs/{job_id}/apply")
def job_apply(
    request: Request,
    job_id: int,
    applied_at: str = Form(""),
    channel: str = Form("company_site"),
    apply_url: str = Form(""),
    resume_doc_id: str = Form(""),
    cover_doc_id: str = Form(""),
    personal_json: str = Form("{}"),
    answers_json: str = Form("{}"),
    notes: str = Form(""),
):
    try:
        personal = json.loads(personal_json or "{}")
        answers = json.loads(answers_json or "{}")
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"Invalid JSON in personal info / answers: {e}") from e
    if not isinstance(personal, dict) or not isinstance(answers, dict):
        raise HTTPException(400, "Personal info and answers must each be a JSON object.")
    try:
        when = datetime.fromisoformat(applied_at).astimezone(timezone.utc) if applied_at else None
    except ValueError as e:
        raise HTTPException(400, "Invalid application date. Use the date/time picker.") from e
    try:
        resume_id = int(resume_doc_id) if resume_doc_id else None
        cover_id = int(cover_doc_id) if cover_doc_id else None
        if any(did is not None and did <= 0 for did in (resume_id, cover_id)):
            raise ValueError("nonpositive document ID")
    except ValueError as e:
        raise HTTPException(400, "Invalid document selection. Choose a document from this job.") from e
    with db.session() as s:
        _job_or_404(s, job_id)
    services.record_application(
        job_id, applied_at=when, channel=channel, apply_url=apply_url or None,
        resume_doc_id=resume_id,
        cover_doc_id=cover_id,
        personal_info=personal, answers=answers, notes=notes or None,
    )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/{job_id}/note")
def job_note(request: Request, job_id: int, text: str = Form(...), kind: str = Form("note")):
    with db.session() as s:
        job = _job_or_404(s, job_id)
        add_event(s, job, kind, text.strip(), source="manual")
        s.commit()
    return RedirectResponse(f"/jobs/{job_id}#timeline", status_code=303)


@router.post("/jobs/{job_id}/edit")
def job_edit(request: Request, job_id: int, title: str = Form(...), url: str = Form(""), location: str = Form(""),
             salary: str = Form(""), notes: str = Form(""), description_md: str = Form("")):
    with db.session() as s:
        job = _job_or_404(s, job_id)
        job.title, job.url, job.location = title.strip(), url.strip() or None, location.strip() or None
        job.salary, job.notes = salary.strip() or None, notes.strip() or None
        if description_md.strip():
            job.description_md = description_md.strip()
        s.add(job)
        s.commit()
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.post("/events/{event_id}/delete")
def event_delete(request: Request, event_id: int):
    with db.session() as s:
        ev = s.get(Event, event_id)
        if ev and ev.source == "manual" and ev.type in ("note", "interview", "call"):
            s.delete(ev)
            s.commit()
    return _back(request)


# ---------------- documents ----------------

def _doc(s, doc_id: int) -> Document:
    d = s.get(Document, doc_id)
    if not d:
        raise HTTPException(404)
    return d


def _pdf_path(d: Document) -> Path:
    if d.render_error:
        raise HTTPException(409, f"PDF rendering failed: {d.render_error}\nEdit the document or fix the renderer, then rerender.")
    if not d.pdf_path or not Path(d.pdf_path).is_file():
        raise HTTPException(404, "PDF file is missing. Open the document editor and rerender this version.")
    return Path(d.pdf_path)


@router.get("/docs/{doc_id}/pdf")
def doc_pdf(doc_id: int, download: int = 0):
    with db.session() as s:
        d = _doc(s, doc_id)
    p = _pdf_path(d)
    if download:
        return FileResponse(p, media_type="application/pdf", filename=p.name,
                            content_disposition_type="attachment")
    # Viewing: our own pdf.js page, so it works even in browsers that download every PDF.
    return RedirectResponse(f"/docs/{doc_id}/view", status_code=307)


@router.get("/docs/{doc_id}/view", response_class=HTMLResponse)
def doc_pdf_view(request: Request, doc_id: int):
    with db.session() as s:
        d = _doc(s, doc_id)
    p = _pdf_path(d)
    return templates.TemplateResponse(request, "pdf_view.html", {"doc_id": doc_id, "filename": p.name})


@router.get("/docs/{doc_id}/raw")
def doc_pdf_raw(doc_id: int):
    """PDF bytes for the viewer page (inline, no file name)."""
    with db.session() as s:
        d = _doc(s, doc_id)
    return FileResponse(_pdf_path(d), media_type="application/pdf",
                        headers={"Content-Disposition": "inline", "Cache-Control": "no-store"})


@router.get("/docs/{doc_id}/tex")
def doc_tex(doc_id: int):
    with db.session() as s:
        d = _doc(s, doc_id)
    if not d.tex_path or not Path(d.tex_path).exists():
        raise HTTPException(404)
    return FileResponse(d.tex_path, media_type="text/plain; charset=utf-8", filename=Path(d.tex_path).name)


@router.get("/docs/{doc_id}/edit", response_class=HTMLResponse)
def doc_edit_form(request: Request, doc_id: int):
    with db.session() as s:
        d = _doc(s, doc_id)
        job = s.get(Job, d.job_id)
    return render(request, "doc_edit.html", doc=d, job=job, content_yaml=yaml.safe_dump(d.content, sort_keys=False, allow_unicode=True, width=100))


@router.post("/docs/{doc_id}/edit")
def doc_edit(request: Request, doc_id: int, content_yaml: str = Form(...)):
    try:
        content = yaml.safe_load(content_yaml)
        assert isinstance(content, dict)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Invalid YAML: {e}") from e
    with db.session() as s:
        old = _doc(s, doc_id)
        job = s.get(Job, old.job_id)
        new = documents.new_version_from_edit(s, old, job, content)
        add_event(s, job, "document", f"Edited {old.kind.replace('_', ' ')} → v{new.version}", source="manual")
        s.commit()
    return RedirectResponse(f"/jobs/{job.id}#documents", status_code=303)


@router.post("/docs/{doc_id}/rerender")
def doc_rerender(request: Request, doc_id: int):
    with db.session() as s:
        d = _doc(s, doc_id)
        job = _job_or_404(s, d.job_id)
        try:
            documents.render(s, d, job)
        except Exception as exc:  # context/profile failures happen before the renderer's own catch
            d.pdf_path = None
            d.render_error = str(exc)
            s.add(d)
        s.commit()
        error = d.render_error
    if error:
        raise HTTPException(422, f"Document could not be rendered: {error}\nFix the document/profile or LaTeX setup, then retry.")
    return _back(request)


# ---------------- add job ----------------

@router.get("/add", response_class=HTMLResponse)
def add_form(request: Request):
    return render(request, "add.html", error=None, url="", text="", company="")


@router.post("/add", response_class=HTMLResponse)
def add_job(request: Request, url: str = Form(""), text: str = Form(""), company: str = Form(""),
            status: str = Form("shortlisted"), score: str = Form("1")):
    from app.discovery import manual
    from app.discovery.store import save_manual

    try:
        if text.strip():
            posting = manual.from_text(text, url=url, company_hint=company.strip())
        elif url.strip():
            posting = manual.from_url(url, company_hint=company.strip())
        else:
            raise FetchError("Give a URL or paste the job text.")
    except Exception as e:  # noqa: BLE001
        return render(request, "add.html", error=str(e), url=url, text=text, company=company)
    job_id, created = save_manual(posting)
    with db.session() as s:
        job = s.get(Job, job_id)
        if status in ALL and job.status == "discovered":
            set_status(s, job, status, source="manual", reason="added by hand")
        s.commit()
    if score and created:
        services.score_async(job_id)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


# ---------------- emails ----------------

@router.get("/emails", response_class=HTMLResponse)
def emails(request: Request, view: str = "unmatched"):
    with db.session() as s:
        q = select(Email).where(Email.processed_at.is_not(None))
        if view == "unmatched":
            q = q.where(Email.job_id.is_(None), Email.ignored == False)  # noqa: E712
        elif view == "ignored":
            q = q.where(Email.ignored == True)  # noqa: E712
        else:
            q = q.where(Email.job_id.is_not(None))
        rows = s.exec(q.order_by(Email.date.desc()).limit(200)).all()
        jobs = s.exec(
            select(Job, Company).join(Company, Job.company_id == Company.id, isouter=True)
            .where(Job.status.not_in(["discovered", "dismissed"])).order_by(Company.name, Job.title)
        ).all()
        linked = {j.id: (j, c) for j, c in s.exec(
            select(Job, Company).join(Company, Job.company_id == Company.id, isouter=True)
            .where(Job.id.in_({r.job_id for r in rows if r.job_id}))).all()}
    return render(request, "emails.html", rows=rows, jobs=jobs, view=view, linked=linked)


@router.post("/emails/{email_id}/link")
def email_link(request: Request, email_id: int, job_id: int = Form(...)):
    from app.gmail.sync import link_email

    link_email(email_id, job_id)
    return _back(request, "/emails")


@router.post("/emails/{email_id}/ignore")
def email_ignore(request: Request, email_id: int):
    with db.session() as s:
        e = s.get(Email, email_id)
        e.ignored = True
        s.add(e)
        s.commit()
    return _back(request, "/emails")


@router.post("/emails/{email_id}/create-job")
def email_create_job(request: Request, email_id: int):
    from app.gmail.sync import create_job_from_email, link_email
    from app.gmail.parse import ParsedEmail

    with db.session() as s:
        row = s.get(Email, email_id)
        e = ParsedEmail(row.gmail_id, row.thread_id, row.from_addr, row.from_name or "", row.to_addr or "",
                        row.subject, aware(row.date), row.snippet or "", row.body_text or "")
        job = create_job_from_email(s, e, row.classification or {})
        if job.status == "discovered":
            set_status(s, job, "applied", source="manual", reason="created from email")
        s.commit()
        job_id = job.id
    link_email(email_id, job_id)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.get("/emails/{email_id}", response_class=HTMLResponse)
def email_view(request: Request, email_id: int):
    with db.session() as s:
        e = s.get(Email, email_id)
        if not e:
            raise HTTPException(404)
    return templates.TemplateResponse(request, "_email.html", {"e": e})


# ---------------- companies ----------------

@router.get("/companies", response_class=HTMLResponse)
def companies(request: Request):
    with db.session() as s:
        rows = s.exec(select(Company).order_by(Company.watch.desc(), Company.name)).all()
        counts = dict(s.exec(select(Job.company_id, func.count()).group_by(Job.company_id)).all())
    return render(request, "companies.html", rows=rows, counts=counts)


@router.post("/companies")
def company_add(request: Request, name: str = Form(...), ats: str = Form("none"), slug: str = Form(""),
                domain: str = Form("")):
    from app.discovery.store import get_or_create_company

    name, slug, domain = name.strip(), slug.strip(), domain.strip().lower()
    with db.session() as s:
        c = get_or_create_company(s, name)
        c.ats, c.ats_slug, c.domain, c.watch = ats, slug or None, domain or None, True
        s.add(c)
        s.commit()
    # Keep companies.yaml as the editable source of truth.
    data = config.load_yaml(config.COMPANIES_PATH) or {"companies": []}
    if not any(x.get("name") == name for x in data.get("companies") or []):
        entry = {"name": name, "ats": ats}
        if slug:
            entry["slug"] = slug
        if domain:
            entry["domain"] = domain
        with config.COMPANIES_PATH.open("a", encoding="utf-8") as f:
            flow = yaml.safe_dump(entry, default_flow_style=True, sort_keys=False, allow_unicode=True, width=1000)
            f.write(f"  - {flow.strip()}\n")
    return RedirectResponse("/companies", status_code=303)


@router.post("/companies/{company_id}/toggle")
def company_toggle(request: Request, company_id: int):
    with db.session() as s:
        c = s.get(Company, company_id)
        c.watch = not c.watch
        s.add(c)
        s.commit()
    return _back(request, "/companies")


# ---------------- profile & actions ----------------

@router.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request):
    return render(request, "profile.html", p=prof.load(), path=str(config.profile_path()),
                  skills=prof.all_skills(), settings_path=str(config.SETTINGS_PATH))


@router.post("/actions/{name}")
def action(request: Request, name: str):
    if name not in ("discover", "gmail"):
        raise HTTPException(404)
    jobs_runner.start_in_background(name)
    return _back(request)


@router.get("/actions/status", response_class=HTMLResponse)
def action_status(request: Request):
    return templates.TemplateResponse(request, "_runs.html", _common(request))


# ---------------- apply bot ----------------

APPLY_STATUS = {
    "queued": "Queued", "preparing": "Preparing documents", "opening": "Opening the page", "filling": "Filling the form",
    "needs_user": "Needs you", "review": "Ready for review", "submitting": "Submitting", "submitted": "Submitted",
    "drafted": "Email ready", "failed": "Failed", "cancelled": "Cancelled",
}
templates.env.globals["APPLY_STATUS"] = APPLY_STATUS


@router.post("/jobs/{job_id}/autoapply")
def job_autoapply(job_id: int):
    # Share the API's lock and eligibility/policy checks: a double click must not
    # create a second attempt, including after a failed or ambiguous submission.
    from app.agent_api import _dispatch, start_once

    with _dispatch:
        result = start_once(job_id, use_configured_auto_submit=False)
    return RedirectResponse(f"/apply/{result['run_id']}", status_code=303)


@router.get("/apply", response_class=HTMLResponse)
def apply_list(request: Request):
    from app.models import ApplyRun

    with db.session() as s:
        rows = s.exec(select(ApplyRun, Job, Company).join(Job, ApplyRun.job_id == Job.id)
                      .join(Company, Job.company_id == Company.id, isouter=True)
                      .order_by(ApplyRun.updated_at.desc()).limit(200)).all()
    return render(request, "apply_list.html", rows=rows,
                  settings=config.settings()["apply"])


def _run_ctx(run_id: int) -> dict:
    from app.models import ApplyRun

    with db.session() as s:
        run = s.get(ApplyRun, run_id)
        if run is None:
            raise HTTPException(404)
        job = s.get(Job, run.job_id)
        company = s.get(Company, job.company_id) if job.company_id else None
        resume = s.get(Document, run.resume_doc_id) if run.resume_doc_id else None
        cover = s.get(Document, run.cover_doc_id) if run.cover_doc_id else None
    rows = [r for r in run.fields or [] if "final" not in r]
    return {"run": run, "job": job, "company": company, "resume": resume, "cover": cover, "rows": rows}


@router.get("/apply/{run_id}", response_class=HTMLResponse)
def apply_page(request: Request, run_id: int):
    return render(request, "apply.html", **_run_ctx(run_id))


@router.get("/apply/{run_id}/panel", response_class=HTMLResponse)
def apply_panel(request: Request, run_id: int, v: str = ""):
    ctx = _run_ctx(run_id)
    stamp = f"{ctx['run'].status}|{ctx['run'].updated_at}"
    if v and v == stamp:
        return Response(status_code=204)  # nothing changed: HTMX keeps the old panel
    return templates.TemplateResponse(request, "_apply_panel.html", {**ctx, "stamp": stamp})


@router.post("/apply/{run_id}/{cmd}")
def apply_command(run_id: int, cmd: str):
    from app.apply import engine
    from app.agent_api import _dispatch, actions
    from app.models import ApplyRun

    if cmd not in ("continue", "submit", "cancel", "manual_done", "not_sent", "front"):
        raise HTTPException(404)
    with _dispatch:
        with db.session() as s:
            run = s.get(ApplyRun, run_id)
            if run is None:
                raise HTTPException(404, "Apply run not found")
            if cmd in ("continue", "submit"):
                allowed = cmd in actions(s, run)
            elif cmd == "manual_done":
                allowed = run.status in ("needs_user", "review", "drafted")
            elif cmd == "not_sent":
                allowed = run.status == "needs_user" and run.phase == "submit"
            elif cmd == "cancel":
                allowed = run.status not in ("submitted", "cancelled", "failed") and run.phase != "submit"
            else:  # merely focus an existing browser tab; never submits
                allowed = True
            if not allowed:
                raise HTTPException(409, "This action is not allowed in the current run state. Return to the run and review its status; reconcile uncertain submissions manually.")
        try:
            accepted = engine.command(run_id, cmd)
        except ValueError as exc:
            raise HTTPException(409, f"Apply action refused: {exc}") from exc
        if accepted is False:
            raise HTTPException(409, "The run changed before this action could start. Return to the run and review its status.")
    return RedirectResponse(f"/apply/{run_id}", status_code=303)


@router.get("/apply/{run_id}/screenshot")
def apply_screenshot(run_id: int):
    from app.apply import engine
    from app.models import ApplyRun

    with db.session() as s:
        run = s.get(ApplyRun, run_id)
    p = engine.screenshot_path(run) if run else None
    if not p:
        raise HTTPException(404)
    return FileResponse(p, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.get("/apply/{run_id}/email.eml")
def apply_email_file(run_id: int):
    from app.apply import email_apply
    from app.models import ApplyRun

    with db.session() as s:
        run = s.get(ApplyRun, run_id)
    p = email_apply.eml_path(run) if run else None
    if not p or not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="message/rfc822", filename=p.name)
