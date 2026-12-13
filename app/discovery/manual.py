"""Add a job by URL or pasted text."""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qs, urlparse

from app.discovery import ats
from app.discovery.base import FetchError, Posting, client, html_to_md, is_remote_text
from app.llm.backend import run_json

_GH = re.compile(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)/jobs/(\d+)")
_LEVER = re.compile(r"jobs\.lever\.co/([\w.-]+)/([0-9a-f-]{36})")
_ASHBY = re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)/([0-9a-f-]{36})")

# Sites whose terms forbid automated access. We never fetch these; the user pastes the text.
NO_FETCH_HOSTS = ("linkedin.com", "indeed.", "glassdoor.", "xing.com")


def detect_ats(url: str) -> Optional[tuple[str, str, str]]:
    """Return (ats, slug, job_id) for a known ATS URL."""
    if m := _GH.search(url):
        return "greenhouse", m.group(1), m.group(2)
    if m := _LEVER.search(url):
        return "lever", m.group(1), m.group(2)
    if m := _ASHBY.search(url):
        return "ashby", m.group(1), m.group(2)
    q = parse_qs(urlparse(url).query)
    if "gh_jid" in q:  # Greenhouse job embedded on a company site; slug unknown.
        return None
    return None


_EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "company": {"type": "string"},
        "title": {"type": "string"},
        "location": {"type": "string"},
        "remote": {"type": "boolean"},
        "salary": {"type": "string"},
        "description_md": {
            "type": "string",
            "description": "the full job description as Markdown: tasks, requirements, benefits. Keep all requirement details.",
        },
        "is_job_posting": {"type": "boolean"},
    },
    "required": ["company", "title", "location", "remote", "salary", "description_md", "is_job_posting"],
    "additionalProperties": False,
}

_EXTRACT_PROMPT = """Extract the job posting from this page text. Copy the description faithfully
(do not summarize requirements away). Use empty strings for unknown fields.
{hint}
PAGE TEXT:
{text}
"""


def extract_with_llm(text: str, url: Optional[str] = None, company_hint: str = "") -> Posting:
    hint = f"URL: {url}\n" if url else ""
    if company_hint:
        hint += f"Company (given by user): {company_hint}\n"
    data = run_json(_EXTRACT_PROMPT.format(hint=hint, text=text[:30000]), _EXTRACT_SCHEMA)
    if not data.get("is_job_posting"):
        raise FetchError("The text does not look like a job posting.")
    return Posting(
        source="manual",
        company=company_hint or data["company"] or "Unknown company",
        title=data["title"] or "Untitled role",
        url=url,
        location=data["location"] or None,
        remote=bool(data["remote"]) or is_remote_text(data["location"]),
        salary=data["salary"] or None,
        description_md=data["description_md"] or text[:20000],
    )


def from_url(url: str, company_hint: str = "") -> Posting:
    url = url.strip()
    found = detect_ats(url)
    if found:
        kind, slug, job_id = found
        if kind == "greenhouse":
            p = ats.fetch_greenhouse_one(slug, job_id)
        elif kind == "lever":
            p = ats.fetch_lever_one(slug, job_id)
        else:
            matches = [p for p in ats.fetch_ashby(slug, slug) if p.external_id == job_id]
            if not matches:
                raise FetchError("Ashby job not found on the board (maybe closed).")
            p = matches[0]
        if company_hint:
            p.company = company_hint
        elif p.company == slug:
            p.company = slug.replace("-", " ").title()
        return p
    host = urlparse(url).netloc.lower()
    if any(h in host for h in NO_FETCH_HOSTS):
        raise FetchError(
            f"{host} does not allow automated access. Open the page, copy the job text, and use 'Paste text'."
        )
    with client() as c:
        c.headers["Accept"] = "text/html,application/xhtml+xml"
        r = c.get(url)
        r.raise_for_status()
    text = html_to_md(r.text) or ""
    p = extract_with_llm(text, url, company_hint)
    return p


def from_text(text: str, url: str = "", company_hint: str = "") -> Posting:
    return extract_with_llm(text, url or None, company_hint)
