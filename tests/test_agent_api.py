"""In-process ASGI tests; no tracker lifespan, browser, profile or Gmail."""
import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.models import Application, ApplyRun, Job, utcnow

BASE = '/api/applier-hermes/v1'
HEADERS = {'X-Applier-Hermes': '1'}


def client(peer='127.0.0.1'):
    return TestClient(app, base_url='http://127.0.0.1:8766', client=(peer, 45000), headers=HEADERS)


def seed(title='Designer', **kw):
    with db.session() as s:
        row = Job(title=title, dedupe_key=title, url='https://jobs.example.test/42', **kw)
        s.add(row)
        s.commit()
        return row.id


def test_local_service_identity_and_filtered_summary():
    c = client()
    assert c.get(BASE + '/info').json() == {'service': 'applier-hermes', 'version': 1}
    jid = seed(score=4.5, status='shortlisted')
    seed('Other', score=2)
    params = {'status': 'shortlisted', 'min_score': 4}
    rows = c.get(BASE + '/jobs', params=params).json()
    assert rows['total'] == 1 and [r['id'] for r in rows['jobs']] == [jid]
    assert c.get(BASE + '/summary', params=params).json() == {'total': 1, 'by_status': {'shortlisted': 1}}
    assert c.get(BASE + f'/jobs/{jid}').json()['job']['title'] == 'Designer'
    assert c.get(BASE + '/jobs/999').status_code == 404


@pytest.mark.parametrize(('peer', 'headers'), [
    ('192.0.2.1', {}), ('127.0.0.1', {'X-Applier-Hermes': ''}),
    ('127.0.0.1', {'Host': 'rebind.test:8766'}), ('127.0.0.1', {'Origin': 'http://bad.test'}),
    ('127.0.0.1', {'Sec-Fetch-Site': 'cross-site'}), ('127.0.0.1', {'X-Forwarded-For': '127.0.0.1'}),
])
def test_control_plane_is_for_direct_loopback_machine_clients(peer, headers):
    assert client(peer).get(BASE + '/info', headers=headers).status_code == 403


def test_background_dispatch_has_no_freeform_actions_or_credentials(monkeypatch):
    from app import jobs_runner, services
    c, calls, jid = client(), [], seed()
    monkeypatch.setattr(jobs_runner, 'start_in_background', calls.append)
    monkeypatch.setattr(services, 'score_async', lambda jid: not calls.append(('score', jid)))
    monkeypatch.setattr(services, 'tailor_async', lambda jid: not calls.append(('tailor', jid)))
    for action, target in [('discover', 'discover'), ('sync', 'gmail')]:
        path = BASE + '/tasks/' + action
        assert c.post(path, json={}, headers={'Origin': 'http://example.test'}).status_code == 403
        assert c.post(path, json={'token': 'bogus'}).status_code == 422
        assert c.post(path, json={}).status_code == 202
        assert calls[-1] == target
        assert c.get(path).json()['running'] is False
    for action in ['score', 'tailor']:
        assert c.post(BASE + f'/jobs/{jid}/{action}', json={}).status_code == 202
        assert calls[-1] == (action, jid)
    assert c.post(BASE + '/jobs/999/score', json={}).status_code == 404
    assert c.post(BASE + '/tasks/shell', json={}).status_code in {404, 422}
    assert len(calls) == 4


@pytest.fixture
def worker(monkeypatch):
    from app import config
    from app.apply import engine
    settings = {'apply': {'auto_submit': []}}
    calls = []
    def start(jid):
        calls.append(('start', jid))
        with db.session() as s:
            r = ApplyRun(job_id=jid)
            s.add(r)
            s.commit()
            return r.id
    monkeypatch.setattr(config, 'settings', lambda: settings)
    monkeypatch.setattr(engine, 'start', start)
    monkeypatch.setattr(engine, 'command', lambda rid, cmd: calls.append((cmd, rid)))
    return calls, settings


def test_prepare_reuses_existing_run_and_never_implicitly_opts_in(worker):
    c, jid = client(), seed()
    path = BASE + f'/jobs/{jid}/prepare'
    calls, cfg = worker
    cfg['apply']['auto_submit'] = ['lever']
    assert c.post(path, json={}).status_code == 409
    cfg['apply']['auto_submit'] = []
    assert c.post(path, json={'url': 'https://other.example.test/'}).status_code == 422
    rid = c.post(path, json={}).json()['run_id']
    assert c.post(path, json={}).json() == {'run_id': rid, 'started': False}
    assert calls == [('start', jid)]
    applied = seed('Already applied', status='applied')
    assert c.post(BASE + f'/jobs/{applied}/prepare', json={}).status_code == 409


def test_review_redacts_values_and_commands_are_state_gated(worker):
    c, jid = client(), seed()
    with db.session() as s:
        r = ApplyRun(job_id=jid, status='needs_user', reason='questions', fields=[
            {'label': 'Salary', 'value': 'private-answer', 'filled': False, 'required': True},
            {'kind': 'password', 'label': 'password', 'value': 'private-answer'},
            {'final': {'API key': 'private-answer'}}], log=[{'text': 'private-answer'}])
        s.add(r); s.commit(); rid = r.id
    path = BASE + f'/runs/{rid}'
    review = c.get(path).json()
    assert 'private-answer' not in str(review) and review['review']['fields'][0]['label'] == 'Salary'
    assert review['actions'] == ['continue', 'cancel']
    assert c.post(path + '/submit', json={'confirm_run_id': rid}).status_code == 409
    assert c.post(path + '/continue', json={}).status_code == 202
    with db.session() as s:
        r = s.get(ApplyRun, rid); r.status = 'review'; s.add(r); s.commit()
    assert c.post(path + '/continue', json={}).status_code == 409
    assert c.post(path + '/submit', json={}).status_code == 422
    assert c.post(path + '/submit', json={'confirm_run_id': rid + 1}).status_code == 409
    assert c.post(path + '/submit', json={'confirm_run_id': rid}).status_code == 202
    assert c.post(path + '/manual_done', json={}).status_code in {404, 422}
    assert c.post(path + '/cancel', json={}).status_code == 202
    assert worker[0] == [('continue', rid), ('submit', rid), ('cancel', rid)]


def test_batch_requires_bounded_filters_previews_and_replays_original_slice(worker):
    c = client(); path = BASE + '/batch'
    spec = {'status': 'shortlisted', 'min_score': 4, 'source': 'lever', 'limit': 1}
    def make(name, **changes):
        return seed(name, **({'source': 'lever', 'score': 5, 'status': 'shortlisted'} | changes))
    applied = make('Has application'); attempted = make('Ambiguous run'); active = make('Active run')
    with db.session() as s:
        s.add(Application(job_id=applied)); s.add(ApplyRun(job_id=attempted, status='failed'))
        s.add(ApplyRun(job_id=active, status='needs_user', phase='submit')); s.commit()
    make('Closed', closed_at=utcnow()); make('Busy', task_state='tailoring'); make('Other source', source='manual')
    make('Applied status', status='applied'); make('Below score', score=2)
    first, second = make('Eligible'), make('Also eligible', score=4.5)
    for invalid in [{}, {'status': 'applied'}, {'limit': 0}, {'limit': 6}, {'execute': 'true'}, {'token': 'x'}]:
        body = spec | invalid if invalid else {}
        assert c.post(path, json=body).status_code == 422
    assert c.post(path, json=spec).json()['job_ids'] == [first]
    assert c.post(path, json=spec | {'execute': True}).status_code == 422
    worker[1]['apply']['auto_submit'] = ['lever']
    assert c.post(path, json=spec | {'execute': True, 'request_id': 'example'}).status_code == 409
    assert not worker[0]
    live = spec | {'execute': True, 'request_id': 'example', 'use_configured_auto_submit': True}
    result = c.post(path, json=live).json()
    assert result['job_ids'] == [first] and result['results'][0]['started'] and result['complete']
    assert c.post(path, json=live).json() == result
    assert c.post(path, json=live | {'limit': 2}).status_code == 409
    assert c.post(path, json=spec).json()['job_ids'] == [second]
    assert worker[0] == [('start', first)]
