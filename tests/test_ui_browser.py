"""Real Chromium regression tests. All mutations stay in isolated_db; no employer or model calls."""
import socket
import threading
import time

import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from app import db
from app.main import app
from app.models import ApplyRun, Company, Document, Job


@pytest.fixture(scope='module')
def chromium():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


@pytest.fixture
def ui(chromium):
    with db.session() as s:
        company = Company(name='A very long company name for phone testing', ats='workday',
                          ats_slug='longtenantname.wd3/' + 'LongSiteName' * 12)
        s.add(company); s.commit(); s.refresh(company)
        job = Job(title='Senior Software Engineer / C# .NET Backend Developer (m/w/d)',
                  dedupe_key='ui-browser-test', company_id=company.id, status='tailored',
                  task_state='error: ' + 'legacy-error-' * 80)
        s.add(job); s.commit(); s.refresh(job)
        ids = {'job': job.id}
        for kind in ('resume', 'cover_letter'):
            s.add(Document(job_id=job.id, kind=kind, pdf_path='/missing/example.pdf', content={}))
        run = ApplyRun(job_id=job.id, status='needs_user', reason='reconcile', phase='submit',
                       message='Check the portal before any retry.')
        s.add(run); s.commit(); s.refresh(run); ids['run'] = run.id
    sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen()
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, lifespan='off', log_level='error', access_log=False))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(.02)
    assert server.started
    context = chromium.new_context(viewport={'width': 390, 'height': 844})
    page = context.new_page()
    # Browser tests must work without third-party CDNs or employer sites.
    page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(f'http://127.0.0.1:{port}/') else route.abort())
    yield page, f'http://127.0.0.1:{port}', ids
    context.close()
    server.should_exit = True; thread.join(timeout=10); sock.close()


def _one_page_pdf():
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << >> >>',
               b'<< /Length 0 >>\nstream\n\nendstream']
    data = b'%PDF-1.4\n'; offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data)); data += f'{i} 0 obj\n'.encode() + obj + b'\nendobj\n'
    xref = len(data)
    data += f'xref\n0 {len(offsets)}\n0000000000 65535 f \n'.encode()
    data += b''.join(f'{o:010d} 00000 n \n'.encode() for o in offsets[1:])
    data += f'trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF'.encode()
    return data


def test_pdf_viewer_and_zoom_work_without_internet(ui, tmp_path):
    page, base, ids = ui
    pdf = tmp_path / 'sample.pdf'; pdf.write_bytes(_one_page_pdf())
    with db.session() as s:
        d = Document(job_id=ids['job'], kind='resume', pdf_path=str(pdf), content={})
        s.add(d); s.commit(); s.refresh(d); doc_id = d.id
    page.goto(base + f'/docs/{doc_id}/view', wait_until='networkidle')
    canvas = page.locator('canvas')
    canvas.wait_for(timeout=7000)
    width = canvas.bounding_box()['width']
    page.get_by_role('button', name='Zoom in', exact=True).click()
    page.wait_for_function('(w) => document.querySelector("canvas")?.getBoundingClientRect().width > w + 20', arg=width)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_status_and_note_forms_save_from_phone(ui):
    page, base, ids = ui
    page.goto(base + f'/jobs/{ids["job"]}', wait_until='networkidle')
    page.get_by_role('combobox', name='Change status', exact=True).select_option('shortlisted')
    page.wait_for_load_state('networkidle')
    assert page.get_by_role('combobox', name='Change status', exact=True).input_value() == 'shortlisted'
    page.get_by_placeholder('Add a note…', exact=True).fill('Browser regression note')
    page.locator('form[action$="/note"] button').click()
    page.get_by_text('Browser regression note', exact=True).wait_for()
    with db.session() as s:
        assert s.get(Job, ids['job']).status == 'shortlisted'


def test_website_to_worker_review_and_explicit_submit(ui, tmp_path, monkeypatch):
    """Real tracker UI + worker + Chromium + local HTTP portal; model answers are a recording fixture."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from sqlmodel import select
    from app import config
    from app.apply import answer, engine, sites
    from app.models import Application

    received = []
    form = b'''<!doctype html><h1>Synthetic application fixture</h1><form action="/submit" method="post" enctype="multipart/form-data">
      <label>Name<input name="name" required></label>
      <label>Resume<input type="file" name="resume" required></label>
      <button type="submit">Submit application</button></form>'''

    class Portal(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_GET(self):
            self.send_response(200); self.send_header('Content-Type', 'text/html'); self.end_headers(); self.wfile.write(form)
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers['content-length'])))
            self.send_response(200); self.send_header('Content-Type', 'text/html'); self.end_headers()
            self.wfile.write(b'<h1>Thank you for applying! Your application has been submitted.</h1>')

    portal = ThreadingHTTPServer(('127.0.0.1', 0), Portal)
    thread = threading.Thread(target=portal.serve_forever, daemon=True); thread.start()
    monkeypatch.setattr(sites, 'start_url', lambda *_: f'http://127.0.0.1:{portal.server_port}/form')
    settings = config.settings(); settings['apply'].update(headless=True, notify=False, auto_submit=[])
    monkeypatch.setattr(config, 'settings', lambda: settings)
    monkeypatch.setattr(answer, 'LEARNED_PATH', tmp_path / 'learned.yaml')
    monkeypatch.setattr(answer, 'decide', lambda fields, *_: {
        'answers': [{'id': f['id'], 'value': 'resume' if f['kind'] == 'file' else 'Synthetic Applicant',
                     'source': 'answers', 'confident': True} for f in fields], 'unanswered': []})
    worker = engine.Worker(); monkeypatch.setattr(engine, 'WORKER', worker)
    page, base, _ = ui
    pdf = tmp_path / 'fixture.pdf'; pdf.write_bytes(_one_page_pdf())
    with db.session() as s:
        job = Job(title='Synthetic UI application', url='https://example.test/fixture',
                  dedupe_key='ui-e2e', status='tailored')
        s.add(job); s.commit(); s.refresh(job); jid = job.id
        for kind in ('resume', 'cover_letter'):
            s.add(Document(job_id=jid, kind=kind, pdf_path=str(pdf), content={}))
        s.commit()
    stopped = threading.Event()
    def cleanup(_):
        try:
            if worker.ctx: worker.ctx.close()
            if worker.pw: worker.pw.stop()
        finally:
            stopped.set()
    worker._cmd_test_cleanup = cleanup
    rid = None
    try:
        page.goto(base + f'/jobs/{jid}', wait_until='networkidle')
        page.get_by_role('button', name='Apply with the bot', exact=False).click()
        page.wait_for_url('**/apply/*')
        rid = int(page.url.rsplit('/', 1)[1])
        submit = page.get_by_role('button', name='Submit application', exact=False)
        submit.wait_for(timeout=25000)
        assert received == []  # Merely preparing must never submit.
        with db.session() as s:
            run = s.get(ApplyRun, rid)
            assert run.status == 'review'
            assert all(f.get('filled') for f in run.fields if f.get('required'))
        # A repeated browser POST reuses the same run rather than creating another.
        assert page.request.post(base + f'/jobs/{jid}/autoapply').ok
        with db.session() as s:
            assert len(s.exec(select(ApplyRun).where(ApplyRun.job_id == jid)).all()) == 1
        submit.click()
        page.get_by_text('Application sent. The job is now', exact=False).wait_for(timeout=25000)
        assert len(received) == 1 and b'Synthetic Applicant' in received[0] and b'%PDF' in received[0]
        with db.session() as s:
            assert s.get(ApplyRun, rid).status == 'submitted'
            assert s.get(Job, jid).status == 'applied'
            assert len(s.exec(select(Application).where(Application.job_id == jid)).all()) == 1
    finally:
        if rid:
            worker.send('test_cleanup', rid)
            assert stopped.wait(timeout=20), 'Browser worker cleanup timed out'
        portal.shutdown(); portal.server_close(); thread.join(timeout=3)


def test_company_filter_survives_sort_and_status_tabs(ui):
    from urllib.parse import parse_qs, urlsplit
    page, base, ids = ui
    with db.session() as s:
        company_id = s.get(Job, ids['job']).company_id
    page.goto(base + f'/jobs?company={company_id}&status=all&q=Software', wait_until='networkidle')
    page.locator('select[name="sort"]').select_option('new')
    page.wait_for_url('**sort=new**')
    page.wait_for_load_state('networkidle')
    assert parse_qs(urlsplit(page.url).query)['company'] == [str(company_id)]
    page.get_by_role('tab', name='Active', exact=True).click()
    page.wait_for_load_state('networkidle')
    params = parse_qs(urlsplit(page.url).query)
    assert params['company'] == [str(company_id)] and params['q'] == ['Software']


def test_failed_board_move_restores_card_and_shows_error(ui):
    page, base, ids = ui
    page.goto(base + '/board', wait_until='networkidle')
    page.route(f'**/jobs/{ids["job"]}/status', lambda route: route.abort())
    page.evaluate('''id => {
      const dt = new DataTransfer();
      const card = document.querySelector(`.kcard[data-id="${id}"]`);
      card.dispatchEvent(new DragEvent('dragstart', {bubbles:true,dataTransfer:dt}));
      document.querySelector('.col[data-status="shortlisted"]').dispatchEvent(new DragEvent('drop', {bubbles:true,dataTransfer:dt}));
    }''', ids['job'])
    page.locator('#board-error').wait_for(timeout=4000)
    assert page.locator(f'.col[data-status="tailored"] .kcard[data-id="{ids["job"]}"]').count() == 1
    with db.session() as s:
        assert s.get(Job, ids['job']).status == 'tailored'


def test_live_updates_work_without_internet(ui):
    page, base, _ = ui
    page.goto(base + '/', wait_until='networkidle')
    assert page.evaluate('typeof htmx') == 'object'
    assert not page.locator('script[src^="https://"]').count()


@pytest.mark.parametrize('width', [360, 390, 768, 1440])
@pytest.mark.parametrize('path', ['/', '/jobs?status=all', '/companies', '/jobs/{job}', '/sources'])
def test_phone_pages_do_not_overflow_the_viewport(ui, path, width):
    page, base, ids = ui
    page.set_viewport_size({'width': width, 'height': 844})
    page.goto(base + path.format(**ids), wait_until='networkidle')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), page.evaluate('document.documentElement.scrollWidth')


def test_existing_run_has_resume_link_not_another_start_button(ui):
    page, base, ids = ui
    page.goto(base + f'/jobs/{ids["job"]}', wait_until='networkidle')
    assert page.locator('form[action$="/autoapply"]').count() == 0
    assert page.get_by_role('link', name='Open existing run').get_attribute('href') == f'/apply/{ids["run"]}'


def test_old_errors_do_not_bury_dashboard_actions(ui):
    page, base, _ = ui
    page.goto(base + '/', wait_until='networkidle')
    errors = page.locator('#background-errors')
    assert errors.count() == 1
    assert errors.get_attribute('open') is None
    assert not page.get_by_text('legacy-error-' * 5, exact=False).is_visible()


def test_uncertain_submission_offers_no_continue_or_submit(ui):
    page, base, ids = ui
    page.goto(base + f'/apply/{ids["run"]}', wait_until='networkidle')
    assert page.locator('form[action$="/continue"]').count() == 0
    assert page.locator('form[action$="/submit"]').count() == 0
    assert page.locator('form[action$="/not_sent"]').count() == 1


def test_document_editor_offers_rerender_without_new_version(ui):
    from sqlmodel import select
    page, base, ids = ui
    with db.session() as s:
        d = s.exec(select(Document).where(Document.job_id == ids['job'])).first()
        d.pdf_path = None; d.render_error = 'Fixture renderer unavailable'; s.add(d); s.commit(); did = d.id
    page.goto(base + f'/docs/{did}/edit', wait_until='networkidle')
    assert page.get_by_role('button', name='Rerender PDF', exact=True).is_visible()
    assert page.get_by_text('Fixture renderer unavailable', exact=False).is_visible()


def test_polling_errors_are_visible_instead_of_silent(ui):
    page, base, ids = ui
    page.route('**/apply/*/panel*', lambda route: route.fulfill(
        status=503, headers={'X-Applier-Error': 'true', 'Content-Type': 'text/html'},
        body='<section data-ui-error><h1>Action could not be completed</h1><p>Fixture database unavailable</p></section>'))
    page.goto(base + f'/apply/{ids["run"]}', wait_until='networkidle')
    error = page.locator('#live-error')
    error.wait_for(timeout=7000)
    assert 'Fixture database unavailable' in error.inner_text()
    assert page.locator('#apply-panel').count() == 1


def test_apply_panel_polling_updates_status(ui):
    page, base, ids = ui
    page.goto(base + f'/apply/{ids["run"]}', wait_until='networkidle')
    with db.session() as s:
        run = s.get(ApplyRun, ids['run']); run.message = 'Updated by background worker'; run.status = 'review'
        from app.models import utcnow
        run.updated_at = utcnow(); s.add(run); s.commit()
    page.get_by_text('Updated by background worker', exact=True).wait_for(timeout=7000)
    assert page.locator('form[action$="/submit"]').count() == 1
