"""The apply bot: one worker thread owns a visible Chromium window and works through ApplyRuns.

Flow for one run:
  prepare documents → open the start page → (click "Apply", follow to the real form)
  → per page: CAPTCHA? login/sign-up? → read fields → LLM answers → fill → "Next" …
  → at the submit button: screenshot + review (or submit when auto-submit is on for the site)
  → submit → confirmation found → Application record, status "applied".
Whenever the bot cannot go on (CAPTCHA, unknown answer, failed login, form errors), the run waits in
"needs_user" and the user acts in the browser window, then presses Continue in the app.
"""
from __future__ import annotations

import logging
import hashlib
import json
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from sqlalchemy import text
from sqlmodel import select

from app import config, db

from app.apply import accounts, answer, dom, sites
from app.models import Application, ApplyRun, Company, Document, Job, KV, utcnow
from app.tracker.status import add_event

log = logging.getLogger(__name__)

ACTIVE = ("queued", "preparing", "opening", "filling", "submitting")
WAITING = ("needs_user", "review")
DONE = ("submitted", "drafted", "failed", "cancelled")


class NeedsUser(Exception):
    def __init__(self, reason: str, message: str, phase: str = "fill"):
        super().__init__(message)
        self.reason, self.message, self.phase = reason, message, phase


# ---------------------------------------------------------------- run record helpers

def _update(run_id: int, **values: Any) -> ApplyRun:
    with db.session() as s:
        run = s.get(ApplyRun, run_id)
        for k, v in values.items():
            setattr(run, k, v)
        run.updated_at = utcnow()
        s.add(run)
        s.commit()
        return run


def _log(run_id: int, text: str) -> None:
    log.info("apply #%s: %s", run_id, text)
    with db.session() as s:
        run = s.get(ApplyRun, run_id)
        run.log = (run.log or []) + [{"at": utcnow().isoformat(timespec="seconds"), "text": text}]
        run.updated_at = utcnow()
        s.add(run)
        s.commit()


def _job_event(run_id: int, summary: str, **data: Any) -> None:
    with db.session() as s:
        run = s.get(ApplyRun, run_id)
        job = s.get(Job, run.job_id)
        add_event(s, job, "apply_bot", summary, source="system", data={"run_id": run_id, **data})
        s.commit()


def _notify(text: str) -> None:
    if not config.settings()["apply"].get("notify", True):
        return
    try:
        subprocess.Popen(["notify-send", "-a", "Applier · Hermes", "Applier · Hermes", text],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def latest_docs(s: Any, job_id: int) -> tuple[Optional[Document], Optional[Document]]:
    out = []
    for kind in ("resume", "cover_letter"):
        out.append(s.exec(select(Document).where(Document.job_id == job_id, Document.kind == kind)
                          .order_by(Document.version.desc(), Document.id.desc())).first())
    return out[0], out[1]


def _fingerprint(s, job, resume_doc_id, cover_doc_id):
    if not job or not job.url:
        raise ValueError('Job has no destination URL.')
    pair = []
    for kind, doc_id in [('resume', resume_doc_id), ('cover_letter', cover_doc_id)]:
        doc = s.get(Document, doc_id) if doc_id else None
        if not doc or doc.job_id != job.id or doc.kind != kind or not doc.pdf_path:
            raise ValueError(f'Missing {kind} for this job.')
        if doc.verified is not True or doc.verify_notes or doc.render_error:
            raise ValueError(f'{kind} has unresolved verification or render issues.')
        try:
            path = Path(doc.pdf_path).resolve(strict=True)
            if not path.is_relative_to(config.DOCS_DIR.resolve()) or path.suffix.lower() != '.pdf' or not path.is_file():
                raise ValueError(f'{kind} is not a project document PDF.')
            data = path.read_bytes()
            if not data.startswith(b'%PDF-'):
                raise ValueError(f'{kind} is not a PDF.')
            parsed = subprocess.run(['pdfinfo', '-'], input=data, capture_output=True, timeout=8, env={**os.environ, 'LC_ALL':'C'})
            if parsed.returncode or not re.search(rb'^Pages:\s+[1-9]\d*\s*$', parsed.stdout, re.M):
                raise ValueError(f'{kind} is not a readable PDF with pages.')
        except (OSError, subprocess.SubprocessError) as e:
            raise ValueError(f'Cannot verify {kind} PDF (pdfinfo required).') from e
        pair.append([doc.id, doc.version, hashlib.sha256(data).hexdigest()])
    return json.dumps([job.id, job.url, job.company_id, job.title, pair], ensure_ascii=True)


def approve(job_id: int, resume_doc_id: int, cover_doc_id: int) -> None:
    """Record explicit approval of the specified documents and destination, not future versions."""
    with db.session() as s:
        value = _fingerprint(s, s.get(Job, job_id), resume_doc_id, cover_doc_id)
        key = f'apply_approval:{job_id}'
        row = s.get(KV, key) or KV(key=key, value=value)
        row.value = value
        s.add(row); s.commit()


def _approved(s, job, resume_doc_id, cover_doc_id):
    row = s.get(KV, f'apply_approval:{job.id}')
    try:
        return bool(row and row.value == _fingerprint(s, job, resume_doc_id, cover_doc_id))
    except ValueError:
        return False


def _clean_pair(s, job, run) -> bool:
    """Standing approval (apply.auto_approve_verified_documents): the pair passed every check."""
    try:
        _fingerprint(s, job, run.resume_doc_id, run.cover_doc_id)
        return True
    except ValueError:
        return False


RECONCILE = ("Submission may already have occurred. Do not retry. Check the portal or receipt yourself. "
             "Use 'I submitted it' only after verifying delivery.")


def _submitted(s, job_id):
    return s.exec(select(Application).where(Application.job_id == job_id)).first()


def _origin(url):
    parts = urlsplit(url or '')
    return parts.scheme, parts.netloc.lower()


def _auto_block(s, run, page, btn, live):
    from app import profile
    if profile.is_sample():
        return 'The sample profile is not approved candidate data.'
    cfg = config.settings()['apply']
    site = sites.detect(page.url)
    job = s.get(Job, run.job_id)
    if not (_approved(s, job, run.resume_doc_id, run.cover_doc_id)
            or (cfg.get('auto_approve_verified_documents') and _clean_pair(s, job, run))):
        return 'The exact job and clean, rendered document pair need your approval.'
    if (site not in sites.DOMAINS or site in sites.BOARD_SITES or site not in cfg.get('auto_submit', [])
            or _origin(page.url)[0] != 'https' or _origin(page.url) != _origin(run.start_url)
            or _origin(page.url) != _origin(job.url)):
        return 'The final HTTPS destination is not the approved, allowlisted host.'
    def job_path(url):
        p = urlsplit(url).path.rstrip('/')
        return re.sub(r'/(apply|application)$', '', p)
    if (not job_path(job.url) or job_path(page.url) != job_path(job.url)
            or urlsplit(page.url).query != urlsplit(job.url).query):
        return 'The final page does not match the approved job URL.'
    if (len(page.frames) > 1 or btn.get('frame') or btn.get('target') not in (None, '', '_self')
            or any(_origin(u) != _origin(page.url) for u in (btn.get('action'), btn.get('href')) if u)):
        return 'Embedded forms or a different submission destination require review.'
    rows = [r for r in run.fields or [] if 'kind' in r]
    if not rows or any(r.get('error') or (r.get('required') and not r.get('filled')) or
                       (r.get('filled') and (r.get('confident') is not True or r.get('source') not in
                         ('profile', 'answers', 'learned', 'diversity', 'consent'))) for r in rows):
        return 'An answer or its source needs human review.'
    for f in live:
        if f.get('required') or _has_value(f):
            if not any(r.get('id') == f['id'] and r.get('label') == f.get('label') and r.get('kind') == f['kind']
                       and r.get('frame', '') == f.get('frame', '') and r.get('url') == page.url and r.get('filled')
                       and r.get('observed') == _shown_value(f) for r in rows):
                return 'A live field is new, changed or not positively verified.'
    return None


# ---------------------------------------------------------------- the worker

class Worker:
    def __init__(self) -> None:
        self.q: "queue.Queue[tuple[str, int]]" = queue.Queue()
        self.thread: Optional[threading.Thread] = None
        self.pw = None
        self.ctx = None
        self.pages: dict[int, Any] = {}
        self.lock = threading.Lock()

    # public, thread-safe
    def send(self, cmd: str, run_id: int) -> None:
        with self.lock:
            if not self.thread or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._loop, name="jt-apply", daemon=True)
                self.thread.start()
        self.q.put((cmd, run_id))

    # worker thread only
    def _loop(self) -> None:
        while True:
            cmd, run_id = self.q.get()
            try:
                with db.session() as s:
                    if s.get(ApplyRun, run_id) is None:
                        continue
                getattr(self, f"_cmd_{cmd}")(run_id)
            except NeedsUser as e:
                self._wait_user(run_id, e)
            except Exception as e:  # noqa: BLE001 - keep the worker alive
                log.exception("apply run %s failed", run_id)
                self._shot(run_id, "error")
                _update(run_id, status="needs_user", reason="error", phase="fill",
                        message=f"The bot stopped with an error: {str(e).splitlines()[0][:300]}. "
                                "Fix it in the browser window and press Continue, or cancel.")
                _notify("The apply bot stopped with an error.")

    def _browser(self) -> Any:
        if self.ctx is not None:
            try:
                self.ctx.pages  # noqa: B018 - raises when the window was closed
                return self.ctx
            except Exception:  # noqa: BLE001
                self.ctx = None
        from playwright.sync_api import sync_playwright

        if self.pw is None:
            self.pw = sync_playwright().start()
        cfg = config.settings()["apply"]
        headless = bool(cfg.get("headless", False)) or os.environ.get("JT_APPLY_HEADLESS") == "1"
        profile_dir = config.DATA_DIR / 'browser-profile-hermes'
        profile_dir.mkdir(parents=True, exist_ok=True)
        self.ctx = self.pw.chromium.launch_persistent_context(
            str(profile_dir),
            headless=headless,
            viewport=None if not headless else {"width": 1280, "height": 900},
            args=["--ozone-platform-hint=auto", "--disable-blink-features=AutomationControlled"],
            locale="en-US",
            accept_downloads=False,
        )
        self.ctx.on("close", lambda *_: setattr(self, "ctx", None))
        return self.ctx

    def _page(self, run_id: int) -> Any:
        from playwright.sync_api import Error as BrowserError

        page = self.pages.get(run_id)
        if page is not None and not page.is_closed():
            try:
                # is_closed() is cached. Queue.get() does not pump Playwright's
                # close events while the applicant acts in the visible browser.
                page.wait_for_timeout(0)
                return page
            except BrowserError:
                if not page.is_closed():
                    raise
                self.pages.pop(run_id, None)
        ctx = self._browser()
        blank = [p for p in ctx.pages if p.url in ("about:blank", "")]
        page = blank[0] if blank else ctx.new_page()
        self.pages[run_id] = page
        return page

    def _shot(self, run_id: int, name: str) -> Optional[str]:
        page = self.pages.get(run_id)
        if page is None or page.is_closed():
            return None
        out = config.DATA_DIR / "apply" / str(run_id)
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"{int(time.time())}-{name}.png"
        try:
            page.screenshot(path=str(path), full_page=True, timeout=15000)
        except Exception:  # noqa: BLE001
            try:
                page.screenshot(path=str(path), timeout=10000)
            except Exception:  # noqa: BLE001
                return None
        _update(run_id, screenshot=str(path))
        return str(path)

    def _wait_user(self, run_id: int, e: NeedsUser) -> None:
        page = self.pages.get(run_id)
        url = page.url if page is not None and not page.is_closed() else None
        self._shot(run_id, e.reason)
        values = {"current_url": url} if url and url != "about:blank" else {}
        _update(run_id, status="needs_user", reason=e.reason, message=e.message, phase=e.phase, **values)
        _log(run_id, f"Waiting for you ({e.reason}): {e.message}")
        if page is not None and not page.is_closed():
            try:
                page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass
        _notify(e.message)

    # ------------------------------------------------------------ commands

    def _cmd_start(self, run_id: int) -> None:
        with db.session() as s:
            run = s.get(ApplyRun, run_id)
            if run is None or run.status != 'queued' or run.phase == 'submit':
                return
            job = s.get(Job, run.job_id)
            company = s.get(Company, job.company_id) if job.company_id else None
            resume, cover = latest_docs(s, job.id)
        if not resume or not cover:
            _update(run_id, status="preparing", message="Tailoring the resume and cover letter first (2-3 minutes).")
            from app import services

            services.tailor_now(job.id)
            with db.session() as s:
                resume, cover = latest_docs(s, job.id)
        url = sites.start_url(job, company)
        site = sites.detect(url)
        _update(run_id, resume_doc_id=resume.id if resume else None, cover_doc_id=cover.id if cover else None)
        # Arbeitsagentur jobs without an external link: look for an email or link in the description.
        if site == "arbeitsagentur":
            contact = sites.contact_from_description(job.description_md)
            if contact["links"]:
                url, site = contact["links"][0], sites.detect(contact["links"][0])
                _log(run_id, f"Using the application link from the description: {url}")
            elif contact["emails"]:
                return self._email_application(run_id, contact["emails"][0])
        auto = site in (config.settings()["apply"].get("auto_submit") or [])
        _update(run_id, status="opening", site=site, start_url=url, auto_submit=auto, message=f"Opening {url}")
        if not url:
            raise NeedsUser("no_form", "This job has no link. Open the application page in the browser window, then press Continue.")
        page = self._page(run_id)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        self._settle(page)
        _log(run_id, f"Opened {url} ({site})")
        self._advance(run_id)

    def _cmd_continue(self, run_id: int) -> None:
        with db.session() as s:
            run = s.get(ApplyRun, run_id)
        if run.status != 'needs_user' or run.phase == 'submit':
            return
        previous = self.pages.get(run_id)
        page = self._page(run_id)
        destination = run.current_url or run.start_url
        # LinkedIn often lands on /feed/ after human authentication. It is not
        # an application page; resume the original job, not its navigation/search controls.
        observed_url = page.url if page.url not in ('about:blank', '') else destination
        landing = (sites.detect(observed_url) == 'linkedin'
                   and urlsplit(observed_url or '').path.rstrip('/') in ('', '/feed')
                   and sites.detect(run.start_url) == 'linkedin'
                   and '/jobs/' in urlsplit(run.start_url or '').path)
        if landing:
            destination = run.start_url
        if page is not previous or page.url in ('about:blank', '') or landing:
            if not destination:
                raise NeedsUser('no_form', 'Open the application page in the browser window, then press Continue.')
            page.goto(destination, wait_until='domcontentloaded', timeout=60000)
            self._settle(page)
        _update(run_id, status='filling', auto_submit=False, reason=None, message='Continuing after human intervention.')
        self._advance(run_id)

    def _cmd_submit(self, run_id: int, automatic: bool = False) -> None:
        with db.session() as s:
            run = s.get(ApplyRun, run_id)
            if run.status != 'review' or run.phase == 'submit':
                return
        page = self.pages.get(run_id)
        if page is None or page.is_closed():
            raise NeedsUser('errors', 'The reviewed tab is closed. Press Continue to reopen and review the form.')
        if accounts.needs_auth(page):
            raise NeedsUser('login', 'Complete authentication yourself, then press Continue.')
        if dom.find_captcha(page):
            raise NeedsUser('captcha', 'Solve the CAPTCHA yourself, then press Continue.')
        if page.url != run.current_url:
            raise NeedsUser('destination', 'The reviewed page changed. Verify the destination before continuing.')
        if self._confirmed(page):
            raise NeedsUser('reconcile', RECONCILE, 'submit')
        live = dom.extract_fields(page)
        errors = dom.visible_errors(page)
        if errors or any(f.get('required') and not _has_value(f) or f.get('invalid') for f in live):
            raise NeedsUser('questions', 'Check the required or invalid fields in the browser, then press Continue.')
        btn = dom.find_button(page, dom.SUBMIT_RE)
        if not btn:
            raise NeedsUser('errors', 'The reviewed submit button is no longer available. Check the form.')
        # Serialize checks and the durable intent before the only side effect that can submit.
        with db.session() as s:
            s.connection().exec_driver_sql('BEGIN IMMEDIATE')
            run = s.get(ApplyRun, run_id)
            if run.status != 'review' or run.phase == 'submit':
                return
            if _submitted(s, run.job_id):
                raise NeedsUser('reconcile', 'An application is already recorded. Do not submit again.', 'submit')
            if automatic:
                reason = _auto_block(s, run, page, btn, live)
                if reason or not run.auto_submit:
                    run.message = 'Review before submitting: ' + (reason or 'Auto-submit is off.')
                    s.add(run); s.commit()
                    return
            run.phase = 'submit'
            run.status = 'submitting'
            run.message = 'Submit attempt reserved; this run will not click twice.'
            s.add(run); s.commit()
        try:
            if page.url != run.current_url:
                raise NeedsUser('reconcile', RECONCILE, 'submit')
            dom.click_button(page, btn)
            _log(run_id, f"Clicked '{btn['text']}' once")
            for _ in range(20):
                page.wait_for_timeout(1000)
                if _origin(page.url) != _origin(run.current_url) or dom.find_captcha(page) or dom.visible_errors(page):
                    break
                if self._confirmed(page):
                    return self._finish(run_id)
        except Exception as exc:
            raise NeedsUser('reconcile', RECONCILE, 'submit') from exc
        raise NeedsUser('reconcile', RECONCILE, 'submit')

    def _cmd_cancel(self, run_id: int) -> None:
        with db.session() as s:
            run = s.get(ApplyRun, run_id)
            if run.phase == 'submit':
                # A submit click may have reached the employer. Cancelling would allow a second run.
                _update(run_id, message='Cancel refused: ' + RECONCILE)
                return
        page = self.pages.pop(run_id, None)
        if page is not None and not page.is_closed():
            page.close()
        _update(run_id, status="cancelled", message="Cancelled.")

    def _cmd_not_sent(self, run_id: int) -> None:
        """The applicant checked the portal/mailbox: the uncertain submission did not arrive."""
        with db.session() as s:
            run = s.get(ApplyRun, run_id)
            if run.phase != 'submit' or run.status != 'needs_user':
                return
        page = self.pages.pop(run_id, None)
        if page is not None and not page.is_closed():
            page.close()
        _update(run_id, status='cancelled', reason=None,
                message='You confirmed the application was not received. Start a new run to try again.')
        _log(run_id, 'Applicant confirmed the uncertain submission was not received')

    def _cmd_manual_done(self, run_id: int) -> None:
        page = self.pages.get(run_id)
        if page is not None and not page.is_closed():
            self._capture_final_values(run_id, page, quiet=True)
        self._finish(run_id, manual=True)

    def _cmd_front(self, run_id: int) -> None:
        page = self.pages.get(run_id)
        if page is not None and not page.is_closed():
            page.bring_to_front()

    # ------------------------------------------------------------ steps

    def _settle(self, page: Any) -> None:
        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:  # noqa: BLE001 - some pages never go idle
            pass
        page.wait_for_timeout(800)

    def _confirmed(self, page: Any) -> bool:
        text = dom.page_text(page, 8000)
        return bool(dom.SUCCESS_RE.search(text))

    def _advance(self, run_id: int) -> None:
        cfg = config.settings()["apply"]

        with db.session() as s:
            run = s.get(ApplyRun, run_id)
            job = s.get(Job, run.job_id)
            company = s.get(Company, job.company_id).name if job.company_id else "Unknown company"
            resume = s.get(Document, run.resume_doc_id) if run.resume_doc_id else None
            cover = s.get(Document, run.cover_doc_id) if run.cover_doc_id else None
        files = answer.doc_files(resume, cover)
        page = self._page(run_id)
        clicked_apply = 0
        for step in range(int(cfg.get("max_steps", 12))):
            _update(run_id, status="filling", step=step + 1, current_url=page.url,
                    site=run.site if run.site not in (None, "generic", *sites.BOARD_SITES) else sites.detect(page.url))
            if dom.find_captcha(page):
                raise NeedsUser("captcha", "Solve the CAPTCHA in the browser window, then press Continue.")
            if accounts.needs_auth(page):
                raise NeedsUser("login", "Sign in or create an account yourself in the browser, then press Continue. Do not send credentials to the bot.")
            fields = [f for f in dom.extract_fields(page) if f["kind"] != "password"]
            submit_btn = dom.find_button(page, dom.SUBMIT_RE)
            next_btn = dom.find_button(page, dom.NEXT_RE)
            visible_inputs = [f for f in fields if f["kind"] != "file"]
            # A board's newsletter/search control plus an outbound "Apply now"
            # anchor is not an application form or a final submit boundary.
            apply_link = (not next_btn and (not submit_btn or submit_btn.get("tag") == "a")
                          and any(b.get("href") and not b["disabled"] and dom.APPLY_RE.match(b["text"])
                                  for b in dom.buttons(page)))
            if (apply_link or not (submit_btn or next_btn)
                    or (len(visible_inputs) < 2 and not (submit_btn and visible_inputs))):
                if submit_btn and not fields and step > 0 and not apply_link:
                    return self._review(run_id, page)   # e.g. a final "Review" page with only a submit button

                page = self._click_apply(run_id, page, sites.detect(page.url))
                if page is None:
                    raise NeedsUser("no_form", "I could not find the application form. Open it in the browser window "
                                               "(log in if the site asks), then press Continue.")
                clicked_apply += 1
                if clicked_apply > 3:
                    raise NeedsUser("no_form", "I clicked 'Apply' several times but found no form. Open the form in the browser window, then press Continue.")
                continue
            self._fill_page(run_id, page, fields, job, company, cover, files)
            if submit_btn and not next_btn:
                return self._review(run_id, page)
            if next_btn:
                before = (page.url, sorted(str(f.get("label")) for f in fields))
                self._capture_final_values(run_id, page, quiet=True)
                dom.click_button(page, next_btn)
                _log(run_id, f"Clicked '{next_btn['text']}'")
                self._settle(page)
                after_fields = [f for f in dom.extract_fields(page) if f["kind"] != "password"]
                if (page.url, sorted(str(f.get("label")) for f in after_fields)) == before:
                    errors = dom.visible_errors(page)
                    raise NeedsUser("errors", ("The page did not go on. It shows: " + "; ".join(errors[:4]) if errors
                                               else "The page did not go on after 'Next'. Something is missing")
                                    + ". Fix it in the browser window, then press Continue.")
                continue
            raise NeedsUser("no_form", "I filled the page but found no 'Next' or 'Submit' button. Go on in the browser window, then press Continue.")
        raise NeedsUser("errors", "The form has more pages than I expected. Go on in the browser window, then press Continue.")

    def _click_apply(self, run_id: int, page: Any, site: str) -> Optional[Any]:
        btns = [b for b in dom.buttons(page) if dom.APPLY_RE.match(b["text"]) and not b["disabled"]]
        if not btns:
            if site == "linkedin":
                raise NeedsUser("login", "LinkedIn shows the company's apply link only to logged-in users. Log in to LinkedIn "
                                         "in the browser window (one time; the bot keeps the session), then press Continue. "
                                         "'Easy Apply' jobs you apply to yourself on LinkedIn.")
            return None
        # Prefer "Apply manually" (Workday) and links to other sites ("Apply on company site").
        btns.sort(key=lambda b: (not b["text"].lower().startswith("apply manually"),
                                 "company" not in b["text"].lower() and "unternehmen" not in b["text"].lower()))
        b = btns[0]
        if site == "linkedin" and "easy" in " ".join(x["text"].lower() for x in dom.buttons(page)):
            raise NeedsUser("no_form", "This is a LinkedIn 'Easy Apply' job. The bot does not use Easy Apply "
                                       "(it is against LinkedIn's terms and can restrict your account). Apply on LinkedIn yourself, then press 'I submitted it'.")
        popups: list[Any] = []
        ctx = page.context
        def remember_popup(popup: Any) -> None:
            # target=_blank links may suppress opener, especially if the source
            # closes. An exact link destination also identifies that handoff.
            if popup.opener() is page or (b.get("href") and popup.url == b["href"]):
                popups.append(popup)
        ctx.on("page", remember_popup)
        try:
            try:
                dom.click_button(page, b)
                _log(run_id, f"Clicked '{b['text']}'")
                # Yield for delayed window.open, but never require the launcher
                # to remain alive once its application popup exists.
                if not popups:
                    page.wait_for_timeout(2500)
            except Exception:
                if not any(not popup.is_closed() for popup in popups):
                    raise
            opened = [popup for popup in popups if not popup.is_closed()]
        finally:
            ctx.remove_listener("page", remember_popup)
        if opened:
            page = opened[-1]
            self.pages[run_id] = page
        self._settle(page)
        _update(run_id, current_url=page.url)
        return page

    def _fill_page(self, run_id: int, page: Any, fields: list[dict[str, Any]], job: Any, company: str,
                   cover: Any, files: dict[str, str]) -> None:
        """Answer and fill the open fields of one page, then read the page back.

        A field counts as filled only when its value is visible after writing. Required fields the model
        omitted, left unanswered or that did not take the value stop the run for the applicant."""
        with db.session() as s:
            run = s.get(ApplyRun, run_id)
            step = run.step
        records: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _round in range(3):  # a second round catches follow-up fields that appear after an answer
            # Historical records are audit evidence, not proof the current DOM still has
            # a value (the tab may have closed, reloaded, or reached another page).
            todo = [f for f in fields if f["id"] not in seen and not _has_value(f)]
            seen |= {f["id"] for f in fields}
            if not todo:
                break
            _update(run_id, message=f"Answering {len(todo)} field(s) on page {step} …")
            todo = [f for f in todo if not _is_autofill(f)]
            if not todo:
                break
            res = answer.decide(todo, job, company, cover)
            by_id = {f["id"]: f for f in todo}
            covered: set[str] = set()

            def base(f: dict[str, Any]) -> dict[str, Any]:
                return {"step": step, "id": f["id"], "label": f.get("label"), "kind": f["kind"],
                        "required": f.get("required"), "frame": f.get("frame", ""), "url": page.url}
            for a in res.get("answers") or []:
                f = by_id.get(a.get("id"))
                if f is None or f["id"] in covered:
                    continue
                covered.add(f["id"])
                err = dom.fill_field(page, f, a["value"], files)
                records.append({**base(f), "value": a["value"], "source": a.get("source"),
                                "confident": a.get("confident") is True, "filled": err is None, "error": err})
            for u in res.get("unanswered") or []:
                f = by_id.get(u.get("id"))
                if f is None or f["id"] in covered:
                    continue
                covered.add(f["id"])
                records.append({**base(f), "value": None, "source": None, "confident": False, "filled": False,
                                "error": None, "question": u.get("reason")})
            for f in todo:  # the model skipped these without saying why
                if f["id"] not in covered:
                    records.append({**base(f), "value": None, "source": None, "confident": False, "filled": False,
                                    "error": None, "question": "no answer from the model"})
            page.wait_for_timeout(600)
            fields = [f for f in dom.extract_fields(page) if f["kind"] != "password"]
            # Read back: a write counts only if the page now shows a value.
            live = {f["id"]: f for f in fields}
            for rec in records:
                if rec.get("filled") and "observed" not in rec:
                    f = live.get(rec["id"])
                    if f is None or not _has_value(f):
                        rec["filled"], rec["error"] = False, "the value did not appear on the page"
                    else:
                        rec["observed"] = _shown_value(f)
        with db.session() as s:
            run = s.get(ApplyRun, run_id)
            run.fields = (run.fields or []) + records
            s.add(run)
            s.commit()
        n_ok = sum(1 for r in records if r["filled"])
        _log(run_id, f"Page {step}: filled {n_ok} field(s)" + (f", {len(records) - n_ok} left for you" if len(records) > n_ok else ""))
        open_required = [r for r in records if r.get("required") and not r["filled"]]
        if open_required:
            names = "; ".join(f"“{(r['label'] or '?')[:70]}”" + (f" ({r.get('question') or r.get('error')})" if r.get("question") or r.get("error") else "")
                              for r in open_required[:5])
            raise NeedsUser("questions", f"Answer these in the browser window, then press Continue: {names}")

    def _review(self, run_id: int, page: Any) -> None:
        self._shot(run_id, 'review')
        self._capture_final_values(run_id, page, quiet=True)
        run = _update(run_id, status='review', phase='fill', current_url=page.url, site=sites.detect(page.url),
                      message='Review the destination, documents and answers in the browser before pressing Submit.')
        if run.auto_submit:
            self._cmd_submit(run_id, automatic=True)
            with db.session() as s:
                if s.get(ApplyRun, run_id).status != 'review':
                    return
        _notify('An application is ready for your review.')
        page.bring_to_front()

    def _capture_final_values(self, run_id: int, page: Any, quiet: bool = False) -> None:
        try:
            final = {f.get("label"): _shown_value(f) for f in dom.extract_fields(page) if f["kind"] not in ("password",)}
        except Exception:  # noqa: BLE001
            return
        with db.session() as s:
            run = s.get(ApplyRun, run_id)
            data = {k: v for k, v in final.items() if k}
            run.log = (run.log or []) + ([] if quiet else [{"at": utcnow().isoformat(timespec="seconds"),
                                                            "text": f"Read the final values of {len(final)} field(s)"}])
            run.fields = (run.fields or []) + [{"final": data}]
            s.add(run)
            s.commit()

    def _finish(self, run_id: int, manual: bool = False) -> None:
        from app import services

        with db.session() as s:
            run = s.get(ApplyRun, run_id)
            final: dict[str, Any] = {}
            for r in run.fields or []:
                if "final" in r:
                    final.update(r["final"])
            answered = [r for r in run.fields or [] if "final" not in r]
        self._shot(run_id, "submitted")
        learn = {}
        bot_sources = {r.get("label"): r.get("source") for r in answered}
        for label, value in final.items():
            src = bot_sources.get(label)
            if value in (None, "", []) or src in ("written", "diversity", "consent"):
                continue
            if any(k in (label or "").lower() for k in ("resume", "cv", "lebenslauf", "cover", "anschreiben", "upload", "attach")):
                continue
            learn[label] = value
        if learn:
            answer.save_learned(learn)
        page = self.pages.get(run_id)
        url = page.url if page is not None and not page.is_closed() else run.current_url
        channel = "email" if run.site == "email" else "company_site"
        app_id = services.record_application(
            run.job_id, channel=channel, apply_url=run.start_url or url,
            resume_doc_id=run.resume_doc_id, cover_doc_id=run.cover_doc_id,
            answers={k: v for k, v in final.items() if k} or {r["label"]: r["value"] for r in answered if r.get("label")},
            notes=("Submitted by the apply bot" if not manual else "Applied with the apply bot; you confirmed the submit")
                  + f" (run #{run_id}, {run.site}).",
        )
        _update(run_id, status="submitted", submitted_at=utcnow(), application_id=app_id,
                message="Application sent. The job is now 'Applied'.")
        _log(run_id, "Application recorded" + (f"; learned {len(learn)} answer(s)" if learn else ""))
        if page is not None and not page.is_closed():
            page.wait_for_timeout(1500)
            page.close()
        self.pages.pop(run_id, None)

    def _email_application(self, run_id: int, to: str) -> None:
        from app.apply import email_apply

        _update(run_id, site="email", start_url=f"mailto:{to}", status="filling", message=f"Writing an email application to {to} …")
        result = email_apply.prepare(run_id, to)
        _update(run_id, status="drafted", reason=None, message=result)
        _log(run_id, result)
        _notify("An email application is ready to send.")


def _is_autofill(f: dict[str, Any]) -> bool:
    return f["kind"] == "file" and bool(re.search(r"autofill|auto-fill|parse|automatisch ausfüllen", f.get("label") or "", re.I))


def _has_value(f: dict[str, Any]) -> bool:
    if f["kind"] in ("radio", "checkbox", "buttons"):
        return any(o.get("checked") for o in f.get("options") or [])
    return bool(str(f.get("value") or "").strip())


def _shown_value(f: dict[str, Any]) -> Any:
    if f["kind"] in ("radio", "buttons"):
        return next((o["label"] for o in f.get("options") or [] if o.get("checked")), None)
    if f["kind"] == "checkbox":
        on = [o["label"] for o in f.get("options") or [] if o.get("checked")]
        return on if len(f.get("options") or []) > 1 else bool(on)
    return f.get("value")


WORKER = Worker()


# ---------------------------------------------------------------- API used by the web UI / CLI

def start(job_id: int) -> int:
    with db.session() as s:
        # Reserve the job before checking for an active run. Concurrent UI/API
        # requests must not each queue a separate application for the same job.
        s.connection().exec_driver_sql('BEGIN IMMEDIATE')
        active = s.exec(select(ApplyRun).where(ApplyRun.job_id == job_id,
                                               ApplyRun.status.in_(ACTIVE + WAITING))).first()
        if active:
            return active.id
        run = ApplyRun(job_id=job_id)
        s.add(run)
        s.commit()
        run_id = run.id
    _job_event(run_id, "Started the apply bot")
    WORKER.send("start", run_id)
    return run_id


COMMANDS = ("continue", "submit", "cancel", "manual_done", "not_sent", "front")


def command(run_id: int, cmd: str) -> None:
    """Queue a command for the browser worker. The worker re-checks the run state before acting."""
    if cmd not in COMMANDS:
        raise ValueError(cmd)
    with db.session() as s:
        run = s.get(ApplyRun, run_id)
        if run is None or (run.status in DONE and cmd != "front"):
            return
    if cmd in ("continue", "submit"):
        _update(run_id, message="Working …")
    WORKER.send(cmd, run_id)


def recover_on_startup() -> None:
    """Runs that were in progress when the server stopped lost their browser tab."""
    with db.session() as s:
        for run in s.exec(select(ApplyRun).where(ApplyRun.status.in_(ACTIVE + WAITING))).all():
            run.status = "needs_user"
            if run.phase == "submit":  # a click may have happened before the stop: never re-open to submit
                run.reason, run.message = "reconcile", RECONCILE
            else:
                run.reason = "restart"
                run.message = "The server restarted, so the browser tab is gone. Press Continue to open the form again (filled fields stay only if the site saved them)."
            s.add(run)
        s.commit()


def screenshot_path(run: ApplyRun) -> Optional[Path]:
    return Path(run.screenshot) if run.screenshot and Path(run.screenshot).exists() else None