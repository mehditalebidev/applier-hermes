"""Common job posting shape, HTTP client and text helpers."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
from markdownify import markdownify

USER_AGENT = "job-tracker/0.1 (personal job search tool)"


@dataclass
class Posting:
    source: str                    # greenhouse | lever | ashby | arbeitsagentur | arbeitnow | indeed | linkedin | manual | linkedin_alert
    company: str
    title: str
    external_id: Optional[str] = None
    ats_slug: Optional[str] = None
    url: Optional[str] = None
    location: Optional[str] = None
    remote: bool = False
    description_md: Optional[str] = None
    department: Optional[str] = None
    salary: Optional[str] = None
    posted_at: Optional[datetime] = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def dedupe_key(self) -> str:
        if self.external_id and self.ats_slug and self.source in ("greenhouse", "lever", "ashby", "workday"):
            return f"{self.source}:{self.ats_slug}:{self.external_id}"
        if self.external_id:
            return f"{self.source}:{self.external_id}"
        return f"{self.source}:{norm_key(self.company, self.title, self.location)}"


def norm(text: Optional[str]) -> str:
    text = (text or "").lower()
    text = re.sub(r"\(.*?\)", " ", text)
    text = re.sub(r"\b(m|w|d|f|x|all genders?)\b(/\b(m|w|d|f|x)\b)*", " ", text)
    text = re.sub(r"[^a-z0-9äöüß+#]+", " ", text)
    return " ".join(text.split())


_LEGAL = re.compile(
    r"\b(gmbh|ag|se|kg|kgaa|ug|mbh|co|ohg|gbr|e ?v|inc|llc|ltd|limited|plc|corp|corporation|sa|sas|bv|nv|ab|oy|as|aps|"
    r"group|holding|deutschland|germany)\b"
)


def company_key(name: Optional[str]) -> str:
    """Company name without legal form and punctuation, for matching across job sites."""
    text = re.sub(r"[^a-z0-9äöüß]+", " ", (name or "").lower().replace("&", " "))
    text = _LEGAL.sub(" ", text)
    key = " ".join(text.split())
    return "" if key in ("unknown company", "unknown") else key


def norm_key(company: str, title: str, location: Optional[str] = None) -> str:
    return "|".join([norm(company), norm(title), norm(location)])


def html_to_md(raw: Optional[str], *, unescape: bool = False) -> Optional[str]:
    if not raw:
        return None
    if unescape:
        raw = html.unescape(raw)
    md = markdownify(raw, heading_style="ATX", bullets="-")
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


def parse_dt(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        # Lever uses epoch milliseconds.
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_remote_text(*parts: Optional[str]) -> bool:
    text = " ".join(p or "" for p in parts).lower()
    return any(w in text for w in ("remote", "home office", "homeoffice", "anywhere", "distributed"))


def client() -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(30.0),
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        follow_redirects=True,
    )


class FetchError(RuntimeError):
    pass
