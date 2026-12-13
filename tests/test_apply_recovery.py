"""Recovery regressions exercise Chromium against loopback-only synthetic portals.

These pages are test fixtures, not employer portals or delivery receipts. No account
credentials, model API, real applications, or the user's browser profile are used.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from app import config, db
from app.apply import answer, engine
from app.models import ApplyRun, Job


FORM = '''<!doctype html><title>Local test application</title>
<label>First name<input name="first" required></label>
<label>Last name<input name="last" required></label>
<button type="submit">Submit application</button>'''


@pytest.fixture
def portal():
    pages = {
        '/form': FORM,
        '/gate': '<h1>Sign in</h1><a href="/form">Human completed authentication</a>',
        '/board': '<a href="/form" target="_blank">Apply on company site</a>',
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = pages.get(self.path, '<h1>Missing fixture</h1>').encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{server.server_port}', pages
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setenv('JT_APPLY_HEADLESS', '1')
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(engine, '_notify', lambda *_: None)

    def fixture_answers(fields, *_):
        values = {'First name': 'Local', 'Last name': 'Fixture'}
        return {'answers': [{'id': f['id'], 'value': values[f['label']],
                             'source': 'answers', 'confident': True}
                            for f in fields if f['label'] in values], 'unanswered': []}

    monkeypatch.setattr(answer, 'decide', fixture_answers)
    w = engine.Worker()
    yield w
    if w.ctx is not None:
        w.ctx.close()
    if w.pw is not None:
        w.pw.stop()


def make_run(url, **values):
    with db.session() as s:
        job = Job(title='Local fixture only', dedupe_key='recovery', url=url)
        s.add(job)
        s.flush()
        run = ApplyRun(job_id=job.id, start_url=url, current_url=url,
                       status='needs_user', reason='restart', **values)
        s.add(run)
        s.commit()
        return run.id


def state(rid):
    with db.session() as s:
        return s.get(ApplyRun, rid)


def assert_review_filled(worker, rid):
    assert state(rid).status == 'review', state(rid).message
    page = worker.pages[rid]
    assert page.locator('[name=first]').input_value() == 'Local'
    assert page.locator('[name=last]').input_value() == 'Fixture'
    # Recovery does not silently re-enable automatic submission.
    assert state(rid).auto_submit is False


def test_continue_refills_values_lost_with_closed_page(worker, portal):
    base, _ = portal
    rid = make_run(base + '/form', fields=[
        {'id': 'f1', 'label': 'First name', 'kind': 'text', 'filled': True},
        {'id': 'f2', 'label': 'Last name', 'kind': 'text', 'filled': True},
    ])
    worker._page(rid).goto(base + '/form')
    worker.pages[rid].close()
    worker._cmd_continue(rid)
    assert_review_filled(worker, rid)


def test_apply_popup_survives_source_tab_closing(worker, portal):
    base, _ = portal
    rid = make_run(base + '/board')
    page = worker._page(rid)
    page.goto(base + '/board')
    # Some external-apply redirects close their launcher tab. This is a real
    # Chromium page close, not a Playwright method double.
    page.context.once('page', lambda popup: page.close())
    application = worker._click_apply(rid, page, 'generic')
    assert application is not page
    assert not application.is_closed()
    assert application.url == base + '/form'
    assert worker.pages[rid] is application
    assert state(rid).current_url == application.url


def test_closed_context_continue_reopens_last_destination(worker, portal):
    base, _ = portal
    rid = make_run(base + '/board')
    engine._update(rid, current_url=base + '/form')
    worker._page(rid).goto(base + '/form')
    worker.ctx.close()
    worker._cmd_continue(rid)
    assert worker.pages[rid].url == base + '/form'
    assert_review_filled(worker, rid)


def test_wait_after_tab_close_preserves_recovery_url(worker, portal):
    base, _ = portal
    rid = make_run(base + '/board')
    engine._update(rid, current_url=base + '/form')
    worker._page(rid).goto(base + '/form')
    worker.pages[rid].close()
    worker._wait_user(rid, engine.NeedsUser('errors', 'The tab was closed.'))
    assert state(rid).current_url == base + '/form'
    worker._cmd_continue(rid)
    assert_review_filled(worker, rid)


def test_continue_recovers_close_while_worker_was_idle(worker, portal, monkeypatch):
    import json
    import socket
    import time
    from urllib.request import urlopen
    from playwright.sync_api import sync_playwright

    base, _ = portal
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    worker.pw = sync_playwright().start()
    launch = worker.pw.chromium.launch_persistent_context

    def debug_context(*args, **kwargs):
        kwargs['args'] = [*kwargs.get('args', []), f'--remote-debugging-port={port}']
        return launch(*args, **kwargs)

    monkeypatch.setattr(worker.pw.chromium, 'launch_persistent_context', debug_context)
    rid = make_run(base + '/form')
    page = worker._page(rid)
    page.goto(base + '/form')
    # Close from Chromium's separate loopback debugging endpoint. Unlike
    # page.close(), this does not dispatch the worker's cached close event.
    with urlopen(f'http://127.0.0.1:{port}/json/list') as response:
        targets = json.load(response)
    target = next(t for t in targets if t['url'] == page.url)
    with urlopen(f'http://127.0.0.1:{port}/json/close/{target["id"]}') as response:
        assert b'Target is closing' in response.read()
    time.sleep(0.1)
    worker._cmd_continue(rid)
    assert_review_filled(worker, rid)


@pytest.mark.parametrize('existing_tab', [False, True])
def test_linkedin_login_landing_returns_to_original_job(worker, portal, monkeypatch, existing_tab):
    base, pages = portal
    pages['/feed/'] = '<h1>Home feed</h1><label>Search<input name="search"></label>'
    pages['/jobs/view/42'] = '<a href="/form">Apply on company site</a>'
    from app.apply import sites
    real_detect = sites.detect
    monkeypatch.setattr(sites, 'detect', lambda url: 'linkedin' if url and
                        url.startswith((base + '/feed/', base + '/jobs/')) else real_detect(url))
    rid = make_run(base + '/jobs/view/42')
    engine._update(rid, current_url=base + '/feed/', reason='login', site='linkedin')
    if existing_tab:
        worker._page(rid).goto(base + '/feed/')
    worker._cmd_continue(rid)
    assert worker.pages[rid].url == base + '/form'
    assert_review_filled(worker, rid)


def test_page_without_application_controls_never_gets_filled(worker, portal, monkeypatch):
    base, pages = portal
    pages['/feed/'] = '''<h1>Home</h1><label>Search<input name="search"></label>
        <label>Post<input name="post"></label><label>Newsletter<input name="newsletter"></label>'''
    def no_answers(*_):
        pytest.fail('Search, post and navigation controls are not an application form')
    monkeypatch.setattr(answer, 'decide', no_answers)
    rid = make_run(base + '/feed/')
    with pytest.raises(engine.NeedsUser) as pause:
        worker._cmd_continue(rid)
    assert pause.value.reason == 'no_form'
    assert not state(rid).fields


def test_concurrent_start_creates_and_dispatches_one_run(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    with db.session() as s:
        job = Job(title='Local start fixture', dedupe_key='start-once', url='http://127.0.0.1/fixture')
        s.add(job)
        s.commit()
        jid = job.id
    sent = []
    monkeypatch.setattr(engine.WORKER, 'send', lambda cmd, rid: sent.append((cmd, rid)))
    monkeypatch.setattr(engine, '_job_event', lambda *_: None)
    barrier = threading.Barrier(12)

    def start_once(_):
        barrier.wait(timeout=5)
        return engine.start(jid)

    with ThreadPoolExecutor(max_workers=12) as pool:
        ids = list(pool.map(start_once, range(12)))
    assert len(set(ids)) == 1, ids
    assert sent == [('start', ids[0])]


def test_login_handoff_continue_uses_humans_live_page(worker, portal):
    base, _ = portal
    rid = make_run(base + '/gate')
    with pytest.raises(engine.NeedsUser) as pause:
        worker._cmd_continue(rid)
    assert pause.value.reason == 'login'
    worker._wait_user(rid, pause.value)
    assert state(rid).status == 'needs_user'
    assert not state(rid).fields
    # Simulate the applicant finishing authentication, without credentials.
    page = worker.pages[rid]
    page.get_by_text('Human completed authentication').click()
    worker._cmd_continue(rid)
    assert worker.pages[rid] is page
    assert_review_filled(worker, rid)


def test_restart_continue_restores_run_not_submit_intent(worker, portal):
    base, _ = portal
    rid = make_run(base + '/form', auto_submit=True)
    engine._update(rid, status='filling')
    worker._page(rid).goto(base + '/form')
    worker.ctx.close()
    worker.pw.stop()
    worker.pw = None
    worker.pages.clear()
    engine.recover_on_startup()
    assert state(rid).reason == 'restart'
    worker._cmd_continue(rid)
    assert_review_filled(worker, rid)


@pytest.mark.parametrize('status', ['cancelled', 'review', 'needs_user', 'submitted'])
def test_stale_start_command_cannot_restart_a_run(monkeypatch, status):
    from app import services

    rid = make_run('http://127.0.0.1/fixture')
    engine._update(rid, status=status)
    def no_tailoring(*_):
        pytest.fail('A stale start command must not prepare documents or reopen a browser')
    monkeypatch.setattr(services, 'tailor_now', no_tailoring)
    engine.Worker()._cmd_start(rid)
    assert state(rid).status == status


@pytest.mark.parametrize('target', ['', ' target="_blank"'])
def test_external_apply_link_is_not_final_submit_with_unrelated_field(worker, portal, target):
    base, pages = portal
    # A job board may have a newsletter email box alongside its outbound apply
    # link. That input is not the application, even if the link says Apply now.
    pages['/board'] = ('<label>Newsletter email<input type="email"></label>'
                       f'<a href="{base.replace("127.0.0.1", "localhost")}/form"{target}>Apply now</a>')
    rid = make_run(base + '/board')
    worker._cmd_continue(rid)
    assert worker.pages[rid].url.endswith('/form')
    assert_review_filled(worker, rid)


def test_real_button_metadata_exposes_cross_origin_form_destination(worker, portal):
    from app.apply import dom

    base, pages = portal
    pages['/form'] = ('<form action="http://localhost:9/receive" target="_blank">'
                      '<button type="submit">Submit application</button></form>')
    rid = make_run(base + '/form')
    page = worker._page(rid)
    page.goto(base + '/form')
    button = dom.find_button(page, dom.SUBMIT_RE)
    assert button['action'] == 'http://localhost:9/receive'
    assert button['target'] == '_blank'


def test_concurrent_commands_start_only_one_worker_thread(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    worker = engine.Worker()
    started = []
    release = threading.Event()
    running = threading.Event()

    def loop():
        started.append(threading.get_ident())
        running.set()
        release.wait(timeout=10)

    monkeypatch.setattr(worker, '_loop', loop)
    barrier = threading.Barrier(12)
    def send(_):
        barrier.wait(timeout=5)
        worker.send('front', 0)

    try:
        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(send, range(12)))
        assert running.wait(timeout=3)
        assert len(started) == 1
        assert worker.q.qsize() == 12
    finally:
        release.set()
        if worker.thread:
            worker.thread.join(timeout=3)
