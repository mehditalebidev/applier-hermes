"""Safety gates use only synthetic documents, database rows and local page doubles."""
from types import SimpleNamespace

import pytest
from app import config, db
from app.apply import dom, engine, sites
from app.models import ApplyRun, Job, Document


def make_pdf(path, marker='fixture'):
    # Valid one-page PDF with an xref, no third-party renderer or external data.
    data = b'%PDF-1.4\n%' + marker.encode() + b'\n'
    offsets = [0]
    for i, body in enumerate([b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>', b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>'], 1):
        offsets.append(len(data)); data += f'{i} 0 obj\n'.encode() + body + b'\nendobj\n'
    at = len(data)
    data += b'xref\n0 4\n0000000000 65535 f \n' + b''.join(f'{o:010d} 00000 n \n'.encode() for o in offsets[1:])
    path.write_bytes(data + f'trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{at}\n%%EOF\n'.encode())


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DOCS_DIR', tmp_path)
    with db.session() as s:
        j = Job(title='Sample', dedupe_key='sample', url='https://jobs.lever.co/fixture/1'); s.add(j); s.flush()
        ids = []
        for kind in ['resume','cover_letter']:
            path = tmp_path / (kind+'.pdf'); make_pdf(path, kind)
            d = Document(job_id=j.id, kind=kind, pdf_path=str(path), verified=True); s.add(d); s.flush(); ids.append(d.id)
        run = ApplyRun(job_id=j.id, resume_doc_id=ids[0], cover_doc_id=ids[1], start_url=j.url, current_url=j.url, site='lever', auto_submit=True, status='review')
        s.add(run); s.commit()
        return j.id, *ids, run.id


def test_approval_binds_pdf_bytes_and_job(pair, tmp_path):
    j, r, c, _ = pair
    with pytest.raises(ValueError):
        engine.approve(j, c, r)
    engine.approve(j, r, c)
    with db.session() as s:
        assert engine._approved(s, s.get(Job, j), r, c)
        make_pdf(tmp_path/'resume.pdf', 'different')
        assert not engine._approved(s, s.get(Job, j), r, c)


@pytest.mark.parametrize('bad', ['render_error', 'verify_notes', 'verified', 'missing', 'invalid'])
def test_rejects_bad_document(pair, tmp_path, bad):
    j, r, c, _ = pair
    with db.session() as s:
        d = s.get(Document, r)
        if bad == 'missing': (tmp_path/'resume.pdf').unlink()
        elif bad == 'invalid': (tmp_path/'resume.pdf').write_bytes(b'not a PDF')
        else: setattr(d, bad, {'render_error':'failed', 'verified':False, 'verify_notes':[{'severity':'low','issue':'unresolved'}]}[bad]); s.add(d); s.commit()
    with pytest.raises(ValueError): engine.approve(j, r, c)


@pytest.mark.parametrize('url', ['https://notlever.co/jobs.lever.co/', 'https://jobs.lever.co.example.org/', 'https://unrelated.test/?gh_jid=1', 'https://fakegreenhouse.io/'])
def test_host_classification_is_not_a_substring(url):
    assert sites.detect(url) == 'generic'


def test_success_url_and_generic_thanks_are_not_receipts(monkeypatch):
    pg = SimpleNamespace(url='https://example.test/thank-you?success')
    monkeypatch.setattr(dom, 'page_text', lambda *_: 'Thanks for your interest')
    assert not engine.Worker()._confirmed(pg)


@pytest.fixture
def page(monkeypatch, pair):
    url = 'https://jobs.lever.co/fixture/1'
    pg = SimpleNamespace(url=url, frames=[], is_closed=lambda: False, bring_to_front=lambda: None, wait_for_timeout=lambda _: None, screenshot=lambda **kw: None, close=lambda: None)
    worker = engine.Worker(); worker.pages[pair[-1]] = pg
    monkeypatch.setattr(worker, '_shot', lambda *_: None)
    monkeypatch.setattr(engine, '_notify', lambda *_: None)
    monkeypatch.setattr(dom, 'extract_fields', lambda *_: [{'id':'a','kind':'text','label':'Name','required':True,'value':'Example'}])
    monkeypatch.setattr(dom, 'visible_errors', lambda *_: [])
    monkeypatch.setattr(dom, 'find_captcha', lambda *_: '')
    monkeypatch.setattr(dom, 'find_button', lambda *_: {'id':'b','text':'Submit application','frame':'','href':'','action':url})
    monkeypatch.setattr(dom, 'page_text', lambda *_: '')
    monkeypatch.setattr(config, 'settings', lambda: {'apply':{'auto_submit':['lever'], 'notify': False}})
    from app import profile
    monkeypatch.setattr(profile, 'is_sample', lambda: False)
    return worker, pg


def state(rid):
    with db.session() as s: return s.get(ApplyRun, rid)


@pytest.mark.parametrize('bad', ['unapproved','redirect','sibling_job','sample','inferred','unchecked','changed_document','foreign_action'])
def test_auto_gate_stops_before_click(pair, page, monkeypatch, tmp_path, bad):
    j, r, c, rid = pair; w, pg = page
    if bad != 'unapproved': engine.approve(j,r,c)
    fields = [{'id':'a','kind':'text','label':'Name','required':True,'source':'answers','confident':True,'filled':True, 'observed':'Example','url':pg.url,'frame':''}]
    if bad == 'redirect': pg.url = 'https://jobs.lever.co.invalid/fixture/1'
    if bad == 'sibling_job': pg.url = 'https://jobs.lever.co/other/2'
    if bad == 'sample':
        from app import profile
        monkeypatch.setattr(profile, 'is_sample', lambda: True)
    if bad == 'inferred': fields[0]['source']='inferred'
    if bad == 'unchecked': fields.clear()
    if bad == 'changed_document': make_pdf(tmp_path/'resume.pdf', 'replaced')
    if bad == 'foreign_action': monkeypatch.setattr(dom, 'find_button', lambda *_: {'id':'b','text':'Submit','action':'https://other.invalid/apply'})
    engine._update(rid, fields=fields)
    clicks=[]; monkeypatch.setattr(dom,'click_button',lambda *_: clicks.append(1))
    w._review(rid,pg)
    assert state(rid).status == 'review' and not clicks


def test_uncertain_click_is_durable_and_not_retried(pair,page,monkeypatch):
    j,r,c,rid=pair; w,pg=page; engine.approve(j,r,c)
    engine._update(rid, fields=[{'id':'a','kind':'text','label':'Name','required':True,'source':'answers','confident':True,'filled':True,'observed':'Example','url':pg.url,'frame':''}])
    clicks=[]
    def interrupted(*args):
        clicks.append(state(rid).phase)
        raise TimeoutError('ambiguous browser click')
    monkeypatch.setattr(dom,'click_button',interrupted)
    with pytest.raises(engine.NeedsUser) as exc: w._review(rid,pg)
    w._wait_user(rid,exc.value)
    assert state(rid).reason == 'reconcile' and clicks == ['submit']
    engine.recover_on_startup()
    monkeypatch.setattr(w,'send',lambda cmd,rid: getattr(w,'_cmd_'+cmd)(rid))
    monkeypatch.setattr(engine,'WORKER',w)
    for cmd in ('submit','continue','cancel','submit'): engine.command(rid,cmd)
    assert engine.start(j)==rid and clicks == ['submit'] and state(rid).reason=='reconcile'


def test_omitted_required_or_unobserved_write_blocks_advance(pair,page,monkeypatch):
    j,_,_,rid=pair; w,pg=page
    fs=[{'id':k,'label':k,'required':True,'kind':'text','value':''} for k in ['a','b']]
    monkeypatch.setattr(engine.answer,'decide',lambda *_: {'answers':[{'id':'a','value':'X','source':'profile','confident':True}], 'unanswered':[]})
    monkeypatch.setattr(dom,'fill_field',lambda *_:None)
    monkeypatch.setattr(dom,'extract_fields',lambda *_:fs)
    with pytest.raises(engine.NeedsUser,match='a.*b'): w._fill_page(rid,pg,fs,None,'Sample',None,{})
    assert {f['label'] for f in state(rid).fields if not f['filled']} == {'a','b'}

def _ready(rid, pg):
    engine._update(rid, fields=[{'id':'a','kind':'text','label':'Name','required':True,'source':'answers','confident':True,
                                 'filled':True,'observed':'Example','url':pg.url,'frame':''}])


def _clicks_confirm(monkeypatch):
    clicks = []
    def click(*_):
        clicks.append(1)
        monkeypatch.setattr(dom, 'page_text', lambda *_: 'Thank you for applying! Your application has been submitted.')
    monkeypatch.setattr(dom, 'click_button', click)
    from app import services
    monkeypatch.setattr(services, 'record_application', lambda job_id, **kw: 77)
    return clicks


def test_auto_submit_clicks_once_and_records_on_receipt(pair, page, monkeypatch):
    j, r, c, rid = pair; w, pg = page
    engine.approve(j, r, c); _ready(rid, pg)
    clicks = _clicks_confirm(monkeypatch)
    w._review(rid, pg)
    assert clicks == [1] and state(rid).status == 'submitted' and state(rid).application_id == 77


def test_standing_approval_covers_clean_documents_only(pair, page, monkeypatch, tmp_path):
    j, r, c, rid = pair; w, pg = page
    monkeypatch.setattr(config, 'settings', lambda: {'apply': {'auto_submit': ['lever'], 'notify': False,
                                                               'auto_approve_verified_documents': True}})
    _ready(rid, pg)
    with db.session() as s:
        d = s.get(Document, r); d.verify_notes = [{'severity': 'low', 'issue': 'unsupported claim'}]; s.add(d); s.commit()
    clicks = _clicks_confirm(monkeypatch)
    w._review(rid, pg)
    assert not clicks and state(rid).status == 'review'
    with db.session() as s:
        d = s.get(Document, r); d.verify_notes = []; s.add(d); s.commit()
    w._review(rid, pg)
    assert clicks == [1] and state(rid).status == 'submitted'


def test_reconcile_blocks_cancel_until_applicant_confirms_not_sent(pair, page, monkeypatch):
    j, r, c, rid = pair; w, pg = page
    engine._update(rid, status='needs_user', reason='reconcile', phase='submit')
    w._cmd_cancel(rid)
    assert state(rid).status == 'needs_user' and state(rid).phase == 'submit'
    w._cmd_not_sent(rid)
    assert state(rid).status == 'cancelled'
