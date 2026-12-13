"""Public job board APIs: Greenhouse, Lever, Ashby. No login, no scraping."""
from __future__ import annotations

from typing import Any, Optional

import httpx

from app.discovery.base import FetchError, Posting, client, html_to_md, is_remote_text, parse_dt

# ---------- Greenhouse ----------

GH_LIST = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
GH_ONE = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}"


def parse_greenhouse(job: dict[str, Any], slug: str, company: str) -> Posting:
    loc = (job.get("location") or {}).get("name")
    depts = ", ".join(d.get("name", "") for d in job.get("departments") or [] if d.get("name"))
    return Posting(
        source="greenhouse",
        company=job.get("company_name") or company,
        title=job.get("title", "").strip(),
        external_id=str(job.get("id")),
        ats_slug=slug,
        url=job.get("absolute_url"),
        location=loc,
        remote=is_remote_text(loc, job.get("title")),
        description_md=html_to_md(job.get("content"), unescape=True),
        department=depts or None,
        posted_at=parse_dt(job.get("first_published") or job.get("updated_at")),
    )


def fetch_greenhouse(slug: str, company: str, http: Optional[httpx.Client] = None) -> list[Posting]:
    with (http or client()) as c:
        r = c.get(GH_LIST.format(slug=slug))
        if r.status_code == 404:
            raise FetchError(f"Greenhouse board '{slug}' not found")
        r.raise_for_status()
        return [parse_greenhouse(j, slug, company) for j in r.json().get("jobs") or []]


def fetch_greenhouse_one(slug: str, job_id: str) -> Posting:
    with client() as c:
        r = c.get(GH_ONE.format(slug=slug, job_id=job_id))
        r.raise_for_status()
        return parse_greenhouse(r.json(), slug, slug)


# ---------- Lever ----------

LEVER_LIST = "https://api.lever.co/v0/postings/{slug}?mode=json"
LEVER_ONE = "https://api.lever.co/v0/postings/{slug}/{job_id}"


def parse_lever(job: dict[str, Any], slug: str, company: str) -> Posting:
    cats = job.get("categories") or {}
    parts = [job.get("description") or ""]
    for lst in job.get("lists") or []:
        parts.append(f"<h3>{lst.get('text', '')}</h3><ul>{lst.get('content', '')}</ul>")
    parts.append(job.get("additional") or "")
    salary = None
    if sr := job.get("salaryRange"):
        salary = f"{sr.get('min')}–{sr.get('max')} {sr.get('currency', '')} {sr.get('interval', '')}".strip()
    loc = cats.get("location")
    return Posting(
        source="lever",
        company=company,
        title=(job.get("text") or "").strip(),
        external_id=str(job.get("id")),
        ats_slug=slug,
        url=job.get("hostedUrl"),
        location=loc,
        remote=(job.get("workplaceType") == "remote") or is_remote_text(loc),
        description_md=html_to_md("".join(parts)),
        department=cats.get("team") or cats.get("department"),
        salary=salary,
        posted_at=parse_dt(job.get("createdAt")),
    )


def fetch_lever(slug: str, company: str, http: Optional[httpx.Client] = None) -> list[Posting]:
    with (http or client()) as c:
        r = c.get(LEVER_LIST.format(slug=slug))
        if r.status_code == 404:
            raise FetchError(f"Lever board '{slug}' not found")
        r.raise_for_status()
        return [parse_lever(j, slug, company) for j in r.json() or []]


def fetch_lever_one(slug: str, job_id: str) -> Posting:
    with client() as c:
        r = c.get(LEVER_ONE.format(slug=slug, job_id=job_id))
        r.raise_for_status()
        return parse_lever(r.json(), slug, slug)


# ---------- Ashby ----------

ASHBY_LIST = "https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"


def parse_ashby(job: dict[str, Any], slug: str, company: str) -> Posting:
    locs = [job.get("location")] + [
        s.get("location") for s in job.get("secondaryLocations") or [] if isinstance(s, dict)
    ]
    loc = " / ".join(l for l in locs if l)
    comp = (job.get("compensation") or {}).get("compensationTierSummary")
    return Posting(
        source="ashby",
        company=company,
        title=(job.get("title") or "").strip(),
        external_id=str(job.get("id")),
        ats_slug=slug,
        url=job.get("jobUrl"),
        location=loc or None,
        remote=bool(job.get("isRemote")) or job.get("workplaceType") == "Remote",
        description_md=html_to_md(job.get("descriptionHtml")) or job.get("descriptionPlain"),
        department=job.get("department") or job.get("team"),
        salary=comp,
        posted_at=parse_dt(job.get("publishedAt")),
    )


def fetch_ashby(slug: str, company: str, http: Optional[httpx.Client] = None) -> list[Posting]:
    with (http or client()) as c:
        r = c.get(ASHBY_LIST.format(slug=slug))
        if r.status_code == 404:
            raise FetchError(f"Ashby board '{slug}' not found")
        r.raise_for_status()
        return [parse_ashby(j, slug, company) for j in r.json().get("jobs") or [] if j.get("isListed", True)]


FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}

from app.discovery import bigtech as _bigtech  # noqa: E402

FETCHERS.update(_bigtech.FETCHERS)
DESCRIBERS = dict(_bigtech.DESCRIBERS)
# Sources whose postings come from a company's own job board (watchlist), not a keyword search.
BOARD_SOURCES = tuple(FETCHERS)


def fetch_board(ats: str, slug: str, company: str) -> list[Posting]:
    if ats not in FETCHERS:
        raise FetchError(f"unsupported ATS {ats!r}")
    return FETCHERS[ats](slug, company)
