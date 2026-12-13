"""Which application system a URL belongs to, and where its form starts."""
from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import urlsplit

DOMAINS = {
    'greenhouse': ('greenhouse.io',), 'lever': ('jobs.lever.co', 'jobs.eu.lever.co'),
    'ashby': ('ashbyhq.com',), 'workday': ('myworkdayjobs.com', 'myworkdaysite.com'),
    'successfactors': ('successfactors.com', 'successfactors.eu', 'jobs.sap.com', 'sapsf.com', 'sapsf.eu'),
    'personio': ('jobs.personio.de', 'jobs.personio.com'), 'smartrecruiters': ('smartrecruiters.com',),
    'workable': ('workable.com',), 'join': ('join.com',), 'softgarden': ('softgarden.io', 'softgarden.de'),
    'recruitee': ('recruitee.com',), 'teamtailor': ('teamtailor.com',), 'bamboohr': ('bamboohr.com',),
    'dvinci': ('dvinci.de', 'dvinci.eu', 'd-vinci.de'), 'linkedin': ('linkedin.com',),
    'indeed': ('indeed.com', 'indeed.de'), 'arbeitsagentur': ('arbeitsagentur.de',), 'arbeitnow': ('arbeitnow.com',),
}

# Sites where the bot must log in or create an account before the form.
ACCOUNT_SITES = {"workday", "successfactors"}
# Job boards that only link to the real application page.
BOARD_SITES = {"linkedin", "indeed", "arbeitsagentur", "arbeitnow"}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_RE = re.compile(r"https?://[^\s)\]>\"']+")
APPLY_HINT_RE = re.compile(r"bewerb|apply|application|karriere|career|jobs?\b|stellen", re.I)


def detect(url: Optional[str]) -> str:
    hostname = host(url)
    for name, domains in DOMAINS.items():
        if any(hostname == d or hostname.endswith('.' + d) for d in domains):
            return name
    return "generic"


def host(url: Optional[str]) -> str:
    return (urlsplit(url or "").hostname or "").lower()


def start_url(job: Any, company: Any) -> Optional[str]:
    """The best URL to open first. Known ATS jobs go straight to the form page."""
    url = job.url or ""
    slug = getattr(company, "ats_slug", None)
    ext = job.external_id
    if job.source == "greenhouse" and ext:
        if detect(url) == 'greenhouse':
            return url.split("?")[0]
        return f"https://job-boards.greenhouse.io/{slug}/jobs/{ext}"
    if job.source == "lever" and ext:
        return url.rstrip("/") + ("/apply" if not url.rstrip("/").endswith("/apply") else "")
    if job.source == "ashby" and ext:
        return url.rstrip("/") + ("/application" if not url.rstrip("/").endswith("/application") else "")
    return url or None


def contact_from_description(text: Optional[str]) -> dict[str, list[str]]:
    """Emails and links in a job description (Arbeitsagentur jobs often say 'Bewerbung an …')."""
    text = text or ""
    emails = [e.rstrip(".") for e in EMAIL_RE.findall(text)]
    emails = [e for e in dict.fromkeys(emails) if not re.search(r"noreply|no-reply|datenschutz|privacy", e, re.I)]
    links = [u.rstrip(".,;") for u in dict.fromkeys(URL_RE.findall(text))]
    links = [u for u in links if APPLY_HINT_RE.search(u) and detect(u) not in ("arbeitsagentur",)]
    return {"emails": emails, "links": links}
