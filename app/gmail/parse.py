"""Turn Gmail API messages into plain data, and decide which emails are worth classifying."""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any, Iterable, Optional

from app.discovery.base import html_to_md

# Sending domains of applicant tracking systems and job sites.
ATS_DOMAINS = (
    "greenhouse.io", "greenhouse-mail.io", "lever.co", "hire.lever.co", "ashbyhq.com", "myworkday.com",
    "workday.com", "smartrecruiters.com", "personio.de", "personio.com", "recruitee.com", "join.com",
    "teamtailor.com", "workable.com", "bamboohr.com", "successfactors.com", "softgarden.de",
    "softgarden.io", "jobvite.com", "icims.com", "taleo.net", "breezy.hr", "pinpointhq.com",
    "rippling.com", "dvinci.de", "onlyfy.com", "stepstone.de", "indeed.com", "xing.com",
)
LINKEDIN_ALERT_SENDERS = ("jobalerts-noreply@linkedin.com", "jobs-noreply@linkedin.com", "jobs-listings@linkedin.com")

SUBJECT_HINTS = re.compile(
    r"\b(application|applying|applied|candidacy|interview|position|"
    r"job offer|assessment|coding challenge|take[- ]home|next steps?|"
    r"bewerbung|vorstellungsgespräch|stelle|absage|einladung|kennenlernen)\b",
    re.I,
)

GMAIL_QUERY_BASE = (
    "-in:chats -in:sent -in:drafts -category:social "
    "{{from:({ats}) subject:({subjects}) {company_froms}}}"
)


def gmail_query(company_domains: Iterable[str]) -> str:
    ats = " OR ".join(ATS_DOMAINS + LINKEDIN_ALERT_SENDERS)
    subjects = " OR ".join(
        ["application", "applying", "interview", "bewerbung", "offer", "assessment", "candidacy",
         '"next steps"', "position", "absage", "vorstellungsgespräch"]
    )
    company_froms = " ".join(f"from:{d}" for d in sorted(set(company_domains)) if d)
    return GMAIL_QUERY_BASE.format(ats=ats, subjects=subjects, company_froms=company_froms)


@dataclass
class ParsedEmail:
    gmail_id: str
    thread_id: str
    from_addr: str
    from_name: str
    to_addr: str
    subject: str
    date: datetime
    snippet: str
    body_text: str

    @property
    def from_domain(self) -> str:
        return self.from_addr.rsplit("@", 1)[-1].lower() if "@" in self.from_addr else ""


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def _walk(part: dict[str, Any], out: dict[str, list[str]]) -> None:
    mime = part.get("mimeType", "")
    body = part.get("body") or {}
    if body.get("data") and mime in ("text/plain", "text/html"):
        out.setdefault(mime, []).append(_decode(body["data"]))
    for sub in part.get("parts") or []:
        _walk(sub, out)


def parse_message(msg: dict[str, Any]) -> ParsedEmail:
    payload = msg.get("payload") or {}
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers") or []}
    name, addr = parseaddr(headers.get("from", ""))
    try:
        date = parsedate_to_datetime(headers["date"])
        date = date if date.tzinfo else date.replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        date = datetime.fromtimestamp(int(msg.get("internalDate", "0")) / 1000, tz=timezone.utc)
    parts: dict[str, list[str]] = {}
    _walk(payload, parts)
    if parts.get("text/plain"):
        body = "\n".join(parts["text/plain"])
    elif parts.get("text/html"):
        body = html_to_md("\n".join(parts["text/html"])) or ""
    else:
        body = msg.get("snippet", "")
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return ParsedEmail(
        gmail_id=msg["id"],
        thread_id=msg.get("threadId", msg["id"]),
        from_addr=addr.lower(),
        from_name=name,
        to_addr=headers.get("to", ""),
        subject=headers.get("subject", ""),
        date=date,
        snippet=msg.get("snippet", ""),
        body_text=body[:20000],
    )


def domain_matches(from_domain: str, company_domain: Optional[str]) -> bool:
    if not company_domain or not from_domain:
        return False
    company_domain = company_domain.lower().lstrip("@")
    return from_domain == company_domain or from_domain.endswith("." + company_domain)


def is_linkedin_alert(e: ParsedEmail) -> bool:
    return e.from_addr in LINKEDIN_ALERT_SENDERS


def is_candidate(e: ParsedEmail, company_domains: Iterable[str], known_threads: set[str]) -> bool:
    """Cheap local filter before the LLM: is this email likely about a job application?"""
    if e.thread_id in known_threads:
        return True
    if is_linkedin_alert(e):
        return True
    if any(domain_matches(e.from_domain, d) for d in ATS_DOMAINS):
        return True
    if any(domain_matches(e.from_domain, d) for d in company_domains):
        return True
    return bool(SUBJECT_HINTS.search(e.subject))


_LI_JOB = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)")


def linkedin_job_ids(text: str) -> list[str]:
    seen: list[str] = []
    for m in _LI_JOB.finditer(text):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen
