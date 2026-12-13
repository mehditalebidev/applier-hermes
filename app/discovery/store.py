"""Save postings as jobs: filter, dedupe, mark closed postings, sync the company watchlist."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from sqlmodel import Session, or_, select

from app import config, db
from app.discovery.ats import BOARD_SOURCES, DESCRIBERS, fetch_board
from app.discovery.base import Posting, company_key, norm, norm_key
from app.models import Company, Job, utcnow
from app.tracker.status import add_event, set_status

log = logging.getLogger(__name__)


@dataclass
class RunResult:
    new_job_ids: list[int] = field(default_factory=list)
    seen: int = 0
    filtered_out: int = 0
    closed: int = 0
    errors: list[str] = field(default_factory=list)


def _has_word(text: str, phrase: str) -> bool:
    """Whole-word match on normalized text: 'sre' must not match 'werksreiniger'."""
    phrase = norm(phrase)
    if not phrase:
        return False
    return re.search(rf"(?<![a-z0-9äöüß]){re.escape(phrase)}(?![a-z0-9äöüß])", text) is not None


def _raw_words(text: Optional[str]) -> str:
    """Lowercase words of a location, keeping text in parentheses ('Remote (US)' → 'remote us')."""
    return " ".join(re.sub(r"[^a-z0-9äöüß]+", " ", (text or "").lower()).split())


def passes_filters(p: Posting, search: dict[str, Any]) -> bool:
    title = norm(p.title)
    if any(_has_word(title, x) for x in search.get("exclude_keywords") or []):
        return False
    keywords = search.get("keywords") or []
    if keywords and not any(_has_word(title, k) for k in keywords):
        return False
    locations = search.get("locations") or []
    if locations:
        loc = _raw_words(p.location)
        if any(_has_word(loc, l) for l in locations):
            return True
        if not (search.get("allow_remote", True) and p.remote):
            return False
        # Remote job elsewhere: keep it only if it is open to one of the remote regions,
        # or names no region at all ("Remote").
        regions = search.get("remote_regions") or []
        rest = loc
        for filler in ("remote friendly", "remote first", "fully remote", "remote", "home based", "travel required"):
            rest = rest.replace(filler, " ")
        rest = rest.strip()
        return not rest or any(_has_word(loc, r) for r in regions)
    return True


def get_or_create_company(s: Session, name: str, **fields: Any) -> Company:
    c = s.exec(select(Company).where(Company.name == name)).first()
    if c is None and company_key(name):
        # The same company appears as "DiIT GmbH", "DiIT" or "diit gmbh" on different sites.
        key = company_key(name)
        c = next((x for x in s.exec(select(Company)).all() if company_key(x.name) == key), None)
    if c is None:
        c = Company(name=name, **{k: v for k, v in fields.items() if v is not None})
        s.add(c)
        s.flush()
    else:
        for k, v in fields.items():
            if v is not None and getattr(c, k) in (None, "", "none"):
                setattr(c, k, v)
        s.add(c)
    return c


def find_duplicate(s: Session, p: Posting, company: Company) -> Optional[Job]:
    """Same dedupe key, or (for alert/manual sources) same company + normalized title."""
    job = s.exec(select(Job).where(Job.dedupe_key == p.dedupe_key)).first()
    if job:
        return job
    if p.url:
        job = s.exec(select(Job).where(Job.url == p.url)).first()
        if job:
            return job
    target = norm(p.title)
    for cand in s.exec(select(Job).where(Job.company_id == company.id, Job.closed_at.is_(None))).all():
        if norm(cand.title) == target:
            return cand
    return None


def upsert_posting(s: Session, p: Posting, company: Company) -> tuple[Job, bool]:
    """Insert a new job or refresh an existing one. Return (job, created)."""
    job = find_duplicate(s, p, company)
    now = utcnow()
    if job:
        job.last_seen_at = now
        # Fill details that a weaker source left empty (e.g. LinkedIn alert → later the ATS posting).
        for attr in ("description_md", "location", "url", "salary", "department", "posted_at"):
            if getattr(p, attr) and not getattr(job, attr):
                setattr(job, attr, getattr(p, attr))
        if job.source in ("linkedin_alert", "manual") and p.source in BOARD_SOURCES:
            job.external_id, job.source = p.external_id, p.source
        if job.closed_at:  # it came back
            job.closed_at = None
        s.add(job)
        return job, False
    job = Job(
        company_id=company.id,
        title=p.title,
        location=p.location,
        remote=p.remote,
        url=p.url,
        source=p.source,
        external_id=p.external_id,
        dedupe_key=p.dedupe_key,
        description_md=p.description_md,
        salary=p.salary,
        department=p.department,
        posted_at=p.posted_at,
    )
    s.add(job)
    s.flush()
    opened = f", posted {p.posted_at:%Y-%m-%d}" if p.posted_at else ""
    add_event(s, job, "discovered", f"Found via {p.source}{opened}", source="system", at=now)
    return job, True


def mark_closed(s: Session, company: Company, source: str, live_keys: set[str], result: RunResult) -> None:
    open_jobs = s.exec(
        select(Job).where(Job.company_id == company.id, Job.source == source, Job.closed_at.is_(None))
    ).all()
    for job in open_jobs:
        if job.dedupe_key not in live_keys:
            job.closed_at = utcnow()
            s.add(job)
            add_event(s, job, "posting_closed", "Posting removed from the job board", source="system")
            set_status(s, job, "closed", source="system", reason="posting removed")
            result.closed += 1


def sync_companies_from_yaml(s: Session) -> list[Company]:
    out = []
    for entry in config.companies():
        name = entry.get("name")
        if not name:
            continue
        c = get_or_create_company(s, name)
        c.ats = entry.get("ats", c.ats or "none")
        c.ats_slug = entry.get("slug", c.ats_slug)
        c.domain = entry.get("domain", c.domain)
        c.careers_url = entry.get("careers_url", c.careers_url)
        c.watch = entry.get("watch", True)
        s.add(c)
        out.append(c)
    s.commit()
    return out


def run_discovery(only: Optional[Iterable[str]] = None) -> RunResult:
    """Fetch all watched company boards and store matching postings."""
    result = RunResult()
    search = config.settings()["search"]
    with db.session() as s:
        sync_companies_from_yaml(s)
        companies = s.exec(select(Company).where(Company.watch == True, Company.ats != "none")).all()  # noqa: E712
        for company in companies:
            if only and company.name not in only:
                continue
            try:
                postings = fetch_board(company.ats, company.ats_slug or "", company.name)
            except Exception as e:  # noqa: BLE001 - one bad board must not stop the run
                msg = f"{company.name}: {e}"
                log.warning("discovery failed %s", msg)
                result.errors.append(msg)
                continue
            live: set[str] = set()
            for p in postings:
                result.seen += 1
                live.add(p.dedupe_key)
                if not passes_filters(p, search):
                    result.filtered_out += 1
                    # Keep refreshing jobs we already track, even if filters changed.
                    existing = s.exec(select(Job).where(Job.dedupe_key == p.dedupe_key)).first()
                    if existing:
                        existing.last_seen_at = utcnow()
                        s.add(existing)
                    continue
                describe = DESCRIBERS.get(company.ats)
                if describe and find_duplicate(s, p, company) is None:
                    try:  # full text only for new jobs that pass the filters
                        p.description_md = describe(p) or p.description_md
                    except Exception as e:  # noqa: BLE001
                        result.errors.append(f"{company.name}: description for {p.title!r}: {e}")
                job, created = upsert_posting(s, p, company)
                if created:
                    result.new_job_ids.append(job.id)
            mark_closed(s, company, company.ats, live, result)
            company.last_fetched_at = utcnow()
            s.add(company)
            s.commit()
    if not only:
        settings = config.settings()
        for name, run in SEARCH_SOURCES.items():
            cfg = settings.get(name) or {}
            if cfg.get("enabled"):
                try:
                    run(cfg, search, result)
                except Exception as e:  # noqa: BLE001 - one broken source must not stop the others
                    log.exception("source %s failed", name)
                    result.errors.append(f"{name}: {e}")
    return result


def _store_search_results(source: str, postings: list[Posting], search: dict[str, Any], result: RunResult,
                          fetch_desc: Optional[Callable[[Posting], Optional[str]]] = None) -> None:
    """Save postings from a keyword-search source. Descriptions are fetched only for new jobs that pass."""
    with db.session() as s:
        for p in postings:
            result.seen += 1
            if not passes_filters(p, search):
                result.filtered_out += 1
                continue
            existing = s.exec(select(Job).where(Job.dedupe_key == p.dedupe_key)).first()
            if existing:
                existing.last_seen_at = utcnow()
                s.add(existing)
                s.commit()
                continue
            company = get_or_create_company(s, p.company)
            if fetch_desc and not p.description_md and find_duplicate(s, p, company) is None:
                try:
                    p.description_md = fetch_desc(p)
                except Exception as e:  # noqa: BLE001
                    result.errors.append(f"{source}: description for {p.title!r}: {e}")
                    if "429" in str(e):
                        fetch_desc = None  # rate limited: keep the rest without descriptions
            job, created = upsert_posting(s, p, company)
            if created:
                result.new_job_ids.append(job.id)
            s.commit()


def run_arbeitsagentur(cfg: dict[str, Any], search: dict[str, Any], result: RunResult) -> None:
    """Keyword search on the Bundesagentur für Arbeit job board (all employers, not only the watchlist)."""
    from app.discovery import arbeitsagentur as ba
    from app.discovery.base import client

    try:
        postings = ba.search_all(cfg)
    except Exception as e:  # noqa: BLE001
        result.errors.append(f"Arbeitsagentur: {e}")
        return
    with client() as http:
        _store_search_results("arbeitsagentur", postings, search, result,
                              lambda p: ba.fetch_description(http, p.external_id))


def backfill_linkedin(cfg: dict[str, Any], result: RunResult, limit: int = 30) -> None:
    """Fetch descriptions that a rate limit left empty in an earlier run; those jobs get scored again."""
    from app.discovery import linkedin as li

    with db.session() as s, li.browser_client() as http:
        jobs = s.exec(select(Job).where(Job.source == "linkedin", Job.closed_at.is_(None),
                                        or_(Job.description_md.is_(None), Job.description_md == ""))
                      .order_by(Job.first_seen_at.desc()).limit(limit)).all()
        for job in jobs:
            try:
                desc = li.fetch_description(http, cfg, job.external_id)
            except li.RateLimited:
                result.errors.append("LinkedIn: rate limit while filling in descriptions; the next run continues.")
                return
            if desc:
                job.description_md = desc
                s.add(job)
                s.commit()
                result.new_job_ids.append(job.id)  # score again with the full text


def run_linkedin(cfg: dict[str, Any], search: dict[str, Any], result: RunResult) -> None:
    from app.discovery import linkedin as li

    backfill_linkedin(cfg, result)
    try:
        postings, errors = li.search_all(cfg)
    except Exception as e:  # noqa: BLE001
        result.errors.append(f"LinkedIn: {e}")
        return
    result.errors += errors
    with li.browser_client() as http:
        _store_search_results("linkedin", postings, search, result,
                              lambda p: li.fetch_description(http, cfg, p.external_id))


def run_indeed(cfg: dict[str, Any], search: dict[str, Any], result: RunResult) -> None:
    from app.discovery import indeed

    try:
        postings, errors = indeed.search_all(cfg)
    except Exception as e:  # noqa: BLE001
        result.errors.append(f"Indeed: {e}")
        return
    result.errors += errors
    _store_search_results("indeed", postings, search, result)


def run_arbeitnow(cfg: dict[str, Any], search: dict[str, Any], result: RunResult) -> None:
    from app.discovery import arbeitnow

    postings, errors = arbeitnow.search_all(cfg)
    result.errors += errors
    _store_search_results("arbeitnow", postings, search, result)


SEARCH_SOURCES: dict[str, Callable[[dict[str, Any], dict[str, Any], RunResult], None]] = {
    "arbeitsagentur": run_arbeitsagentur,
    "arbeitnow": run_arbeitnow,
    "indeed": run_indeed,
    "linkedin": run_linkedin,
}


def save_manual(p: Posting) -> tuple[int, bool]:
    with db.session() as s:
        company = get_or_create_company(s, p.company or "Unknown company")
        job, created = upsert_posting(s, p, company)
        s.commit()
        return job.id, created


__all__ = ["run_discovery", "save_manual", "upsert_posting", "passes_filters", "norm_key"]
