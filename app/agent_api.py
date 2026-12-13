"""Versioned control surface for the single, long-running local tracker."""
from __future__ import annotations

import json
import re
from ipaddress import ip_address
from threading import Lock
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlmodel import func, select

from app import config, db, jobs_runner, services
from app.apply import engine
from app.models import Application, ApplyRun, Company, Document, Job

PREFIX = '/api/applier-hermes/v1'
def direct_local_client(request: Request):
    # A non-simple header alone is not authentication. Also verify the actual socket
    # peer and literal Host, reject proxies, and exclude browser/CSRF requests.
    h = request.headers
    try:
        local = bool(request.client and ip_address(request.client.host).is_loopback)
    except ValueError:
        local = False
    if (not local or not re.fullmatch(r'(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?', h.get('host', ''))
            or h.getlist('x-applier-hermes') != ['1'] or len(h.getlist('host')) != 1
            or any(k in h for k in ('origin', 'referer', 'forwarded', 'x-real-ip'))
            or any(k.startswith(('x-forwarded-', 'sec-fetch-')) for k in h)):
        raise HTTPException(403, 'Direct local machine clients only')
    if request.method == 'POST':
        if request.query_params:
            raise HTTPException(422, 'Use a JSON body, not query parameters')
        if h.get('content-type', '').split(';')[0].strip().lower() != 'application/json':
            raise HTTPException(415, 'application/json required')


router = APIRouter(prefix=PREFIX, tags=['local agent'], dependencies=[Depends(direct_local_client)])


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Filters(StrictModel):
    status: str | None = Field(default=None, max_length=50)
    source: str | None = Field(default=None, max_length=64)
    company_id: int | None = Field(default=None, ge=1)
    min_score: float | None = Field(default=None, ge=1, le=5)
    q: str | None = Field(default=None, min_length=1, max_length=200)
    open_only: bool = False

    def conditions(self):
        conditions = []
        for column, value in ((Job.status, self.status), (Job.source, self.source), (Job.company_id, self.company_id)):
            if value is not None:
                conditions.append(column == value)
        if self.min_score is not None:
            conditions.append(Job.score >= self.min_score)
        if self.q:
            conditions.append(Job.title.icontains(self.q, autoescape=True))
        if self.open_only:
            conditions.append(Job.closed_at.is_(None))
        return conditions


class Page(Filters):
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


@router.get('/info')
def info():
    return {'service': 'applier-hermes', 'version': 1}


def require(s, table, row_id):
    row = s.get(table, row_id)
    if row is None:
        raise HTTPException(404, f'{table.__name__} not found')
    return row


def job_view(j, company):
    return {'id': j.id, 'title': j.title, 'company_id': j.company_id, 'company': company, 'source': j.source,
            'status': j.status, 'score': j.score, 'score_summary': j.score_summary, 'location': j.location,
            'remote': j.remote, 'closed_at': j.closed_at, 'first_seen_at': j.first_seen_at,
            'task_state': 'error' if (j.task_state or '').startswith('error:') else j.task_state}


@router.get('/jobs')
def jobs(filters: Annotated[Page, Query()]):
    cond = filters.conditions()
    with db.session() as s:
        total = s.exec(select(func.count(Job.id)).where(*cond)).one()
        rows = s.exec(select(Job, Company.name).outerjoin(Company).where(*cond)
                      .order_by(Job.score.desc(), Job.id).offset(filters.offset).limit(filters.limit))
        return {'total': total, 'jobs': [job_view(j, name) for j, name in rows]}


@router.get('/summary')
def summary(filters: Annotated[Filters, Query()]):
    with db.session() as s:
        counts = dict(s.exec(select(Job.status, func.count(Job.id)).where(*filters.conditions())
                             .group_by(Job.status)).all())
        return {'total': sum(counts.values()), 'by_status': counts}


@router.get('/jobs/{job_id}')
def job(job_id: int):
    with db.session() as s:
        j = require(s, Job, job_id)
        company = s.get(Company, j.company_id) if j.company_id else None
        data = job_view(j, company.name if company else None)
        data.update(description=j.description_md, score_reasons=j.score_reasons, gaps=j.gaps)
        docs = s.exec(select(Document).where(Document.job_id == job_id).order_by(Document.id.desc()))
        return {'job': data, 'documents': [{'id': d.id, 'kind': d.kind, 'version': d.version,
                                            'verified': d.verified, 'has_pdf': bool(d.pdf_path)} for d in docs],
                'application_ids': s.exec(select(Application.id).where(Application.job_id == job_id)).all(),
                'run_ids': s.exec(select(ApplyRun.id).where(ApplyRun.job_id == job_id).order_by(ApplyRun.id.desc())).all()}


Task = Literal['discover', 'sync']
_dispatch = Lock()  # One tracker process owns the worker and serializes agent mutations.


@router.post('/tasks/{task}', status_code=202)
def dispatch_task(task: Task, body: StrictModel):
    jobs_runner.start_in_background('gmail' if task == 'sync' else task)
    return {'accepted': True, 'poll': f'{PREFIX}/tasks/{task}'}


@router.get('/tasks/{task}')
def task_status(task: Task):
    state = jobs_runner.state('gmail' if task == 'sync' else task)
    # Do not echo provider exceptions: they may contain private URLs/credentials.
    return {'running': bool(state.get('running')), 'at': state.get('at'), 'message': state.get('message'),
            'error_count': len(state.get('errors') or [])}


def dispatch_llm(job_id, fn):
    with _dispatch:
        with db.session() as s:
            j = require(s, Job, job_id)
            if j.task_state and not j.task_state.startswith('error:'):
                raise HTTPException(409, 'Job already has an active task')
        accepted = fn(job_id)
    return {'accepted': accepted, 'poll': f'{PREFIX}/jobs/{job_id}'}


@router.post('/jobs/{job_id}/score', status_code=202)
def score(job_id: int, body: StrictModel):
    return dispatch_llm(job_id, services.score_async)


@router.post('/jobs/{job_id}/tailor', status_code=202)
def tailor(job_id: int, body: StrictModel):
    return dispatch_llm(job_id, services.tailor_async)


ELIGIBLE = ('discovered', 'shortlisted', 'tailored')


def eligible_conditions():
    return (Job.status.in_(ELIGIBLE), Job.closed_at.is_(None), Job.task_state.is_(None),
            Job.url.like('https://%'),
            ~select(Application.id).where(Application.job_id == Job.id).exists())


def check_policy(use_configured_auto_submit):
    if config.settings()['apply'].get('auto_submit') and not use_configured_auto_submit:
        raise HTTPException(409, 'Tracker auto-submit allowlist is nonempty; explicit policy opt-in required')


class Prepare(StrictModel):
    use_configured_auto_submit: StrictBool = False


def blocking_run():
    """A previous run blocks a new one unless it was cancelled (cancel is refused after a submit click;
    an uncertain submission becomes 'cancelled' only after the applicant confirms it did not arrive)."""
    return select(ApplyRun.id).where(ApplyRun.job_id == Job.id, ApplyRun.status != 'cancelled').exists()


def start_once(job_id, use_configured_auto_submit):
    with db.session() as s:
        require(s, Job, job_id)
        previous = s.exec(select(ApplyRun.id).where(ApplyRun.job_id == job_id, ApplyRun.status != 'cancelled')
                          .order_by(ApplyRun.id.desc())).first()
        if previous is not None:
            # Never repeat a previous attempt, even if its final outcome was ambiguous.
            return {'run_id': previous, 'started': False}
        eligible = s.exec(select(Job.id).where(Job.id == job_id, *eligible_conditions())).first()
        if eligible is None:
            raise HTTPException(409, 'Job is not eligible for preparation')
    check_policy(use_configured_auto_submit)
    try:
        run_id = engine.start(job_id)
    except ValueError:
        raise HTTPException(409, 'Engine refused this start') from None
    return {'run_id': run_id, 'started': True}


@router.post('/jobs/{job_id}/prepare')
def prepare(job_id: int, body: Prepare):
    with _dispatch:
        return start_once(job_id, body.use_configured_auto_submit)


def actions(s, r):
    if r.status not in ('review', 'needs_user'):
        return []
    if (r.phase == 'submit' or r.application_id or r.submitted_at or
            not s.exec(select(Job.id).where(Job.id == r.job_id, *eligible_conditions())).first()):
        return []  # Ambiguous/post-submit state: inspect manually, never resume from an agent retry.
    return ['submit' if r.status == 'review' else 'continue', 'cancel']


@router.get('/runs/{run_id}')
def run_review(run_id: int):
    """Run state for polling. Answer values are left out; the applicant sees them at human_url."""
    with db.session() as s:
        r = require(s, ApplyRun, run_id)
        fields = [{k: f[k] for k in ('label', 'kind', 'step', 'required', 'filled', 'confident', 'source',
                                     'question', 'error') if f.get(k) is not None}
                  for f in r.fields or [] if isinstance(f, dict) and 'final' not in f and f.get('kind') != 'password']
        return {'run_id': r.id, 'job_id': r.job_id, 'status': r.status, 'reason': r.reason, 'phase': r.phase,
                'message': r.message, 'site': r.site, 'step': r.step, 'updated_at': r.updated_at,
                'application_id': r.application_id, 'auto_submit': r.auto_submit, 'actions': actions(s, r),
                'review': {'fields': fields, 'resume_doc_id': r.resume_doc_id, 'cover_doc_id': r.cover_doc_id,
                           'human_url': f'/apply/{r.id}'}}


class Submit(StrictModel):
    confirm_run_id: int = Field(strict=True, ge=1)


def dispatch_command(run_id, cmd):
    with _dispatch:
        with db.session() as s:
            r = require(s, ApplyRun, run_id)
            if cmd not in actions(s, r):
                raise HTTPException(409, 'Command not allowed in current state; poll run')
        try:
            accepted = engine.command(run_id, cmd)
        except ValueError:
            raise HTTPException(409, 'Engine refused this command') from None
        if accepted is False:
            raise HTTPException(409, 'Run changed; poll run')
    return {'accepted': True, 'poll': f'{PREFIX}/runs/{run_id}'}


@router.post('/runs/{run_id}/submit', status_code=202)
def submit(run_id: int, body: Submit):
    if body.confirm_run_id != run_id:
        raise HTTPException(409, 'Run confirmation does not match')
    return dispatch_command(run_id, 'submit')


@router.post('/runs/{run_id}/{cmd}', status_code=202)
def control(run_id: int, cmd: Literal['continue', 'cancel'], body: StrictModel):
    return dispatch_command(run_id, cmd)

class Approve(StrictModel):
    resume_doc_id: int = Field(strict=True, ge=1)
    cover_doc_id: int = Field(strict=True, ge=1)


@router.post('/jobs/{job_id}/approve')
def approve(job_id: int, body: Approve):
    """Approve exactly these clean, rendered document versions for this job (needed for auto-submit unless
    apply.auto_approve_verified_documents is on). A later document version needs a new approval."""
    with _dispatch:
        with db.session() as s:
            require(s, Job, job_id)
        try:
            engine.approve(job_id, body.resume_doc_id, body.cover_doc_id)
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
    return {'approved': True, 'job_id': job_id}


# ---------------------------------------------------------------- bounded batch

REQUEST_ID = r'^[A-Za-z0-9_.:-]{1,64}$'


class Batch(StrictModel):
    """Prepare applications for the best eligible jobs. Preview unless execute is true."""
    status: Literal['discovered', 'shortlisted', 'tailored']
    min_score: float = Field(ge=1, le=5)
    limit: int = Field(ge=1, le=5)
    source: str | None = Field(default=None, max_length=64)
    company_id: int | None = Field(default=None, ge=1)
    q: str | None = Field(default=None, min_length=1, max_length=200)
    execute: StrictBool = False
    request_id: str | None = Field(default=None, pattern=REQUEST_ID)
    use_configured_auto_submit: StrictBool = False

    def candidates(self, s):
        cond = Filters(status=self.status, source=self.source, company_id=self.company_id,
                       min_score=self.min_score, q=self.q).conditions()
        return s.exec(select(Job.id).where(*cond, *eligible_conditions(), ~blocking_run())
                      .order_by(Job.score.desc(), Job.id).limit(self.limit)).all()


@router.post('/batch')
def batch(body: Batch):
    if not body.execute:
        with db.session() as s:
            return {'preview': True, 'job_ids': body.candidates(s)}
    if not body.request_id:
        raise HTTPException(422, 'execute requires request_id (replays return the first result)')
    key = f'agent_batch:{body.request_id}'
    spec = body.model_dump()
    with _dispatch:
        stored = db.kv_get(key)
        if stored:
            saved = json.loads(stored)
            if saved['spec'] != spec:
                raise HTTPException(409, 'request_id was already used for a different batch')
            return saved['result']
        check_policy(body.use_configured_auto_submit)
        with db.session() as s:
            ids = body.candidates(s)
        results = []
        for job_id in ids:
            try:
                results.append({'job_id': job_id, **start_once(job_id, body.use_configured_auto_submit)})
            except HTTPException as e:
                results.append({'job_id': job_id, 'started': False, 'error': e.detail})
        result = {'preview': False, 'job_ids': ids, 'results': results, 'complete': True,
                  'poll': [f'{PREFIX}/runs/{r["run_id"]}' for r in results if r.get('run_id')]}
        db.kv_set(key, json.dumps({'spec': spec, 'result': result}))
        return result


@router.get('/runs')
def runs(status: str | None = Query(default=None, max_length=30), limit: int = Query(default=25, ge=1, le=100)):
    """Recent runs, newest first: what needs the applicant, what is in review, what was sent."""
    with db.session() as s:
        q = select(ApplyRun, Job.title).join(Job, ApplyRun.job_id == Job.id)
        if status:
            q = q.where(ApplyRun.status == status)
        rows = s.exec(q.order_by(ApplyRun.updated_at.desc()).limit(limit)).all()
        return {'runs': [{'run_id': r.id, 'job_id': r.job_id, 'title': t, 'status': r.status, 'reason': r.reason,
                          'phase': r.phase, 'site': r.site, 'updated_at': r.updated_at} for r, t in rows]}