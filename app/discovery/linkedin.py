"""LinkedIn public job search (the logged-out "guest" pages that linkedin.com/jobs uses).

No LinkedIn account and no login: only the public HTML that any visitor sees. Requests are slow
(a pause between each) and the run stops for LinkedIn when it answers 429 (rate limit).
LinkedIn can change or block these pages at any time; the rest of discovery keeps working.
"""
from __future__ import annotations

import logging
import random
import re
import time
from typing import Any, Iterator, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from app.discovery.base import Posting, html_to_md, is_remote_text, parse_dt

log = logging.getLogger(__name__)

SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")


class RateLimited(RuntimeError):
    pass


def browser_client() -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(30.0),
        headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9,de;q=0.8"},
        follow_redirects=True,
    )


def _pause(cfg: dict[str, Any]) -> None:
    base = float(cfg.get("delay_seconds", 2.5))
    time.sleep(base + random.uniform(0, base / 2))


def _get(http: httpx.Client, url: str, params: Optional[dict[str, Any]] = None) -> Optional[str]:
    r = http.get(url, params=params)
    if r.status_code == 429:
        raise RateLimited("LinkedIn rate limit (429)")
    if r.status_code != 200:
        return None
    return r.text


def _text(el: Any) -> str:
    return " ".join(el.get_text(" ").split()) if el else ""


def _clean_url(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def parse_cards(html: str, *, remote_search: bool = False) -> list[Posting]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for card in soup.select("div.base-search-card"):
        urn = card.get("data-entity-urn") or ""
        m = re.search(r"jobPosting:(\d+)", urn)
        if not m:
            continue
        link = card.select_one("a.base-card__full-link")
        title = _text(card.select_one(".base-search-card__title"))
        company = _text(card.select_one(".base-search-card__subtitle"))
        location = _text(card.select_one(".job-search-card__location"))
        when = card.select_one("time")
        if not title:
            continue
        out.append(Posting(
            source="linkedin",
            company=company or "Unknown company",
            title=title,
            external_id=m.group(1),
            url=_clean_url(link["href"]) if link and link.get("href") else f"https://www.linkedin.com/jobs/view/{m.group(1)}",
            location=location or None,
            remote=remote_search or is_remote_text(location),
            posted_at=parse_dt(when.get("datetime")) if when else None,
        ))
    return out


def parse_detail(html: str) -> tuple[Optional[str], dict[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    markup = soup.select_one(".show-more-less-html__markup")
    desc = html_to_md(markup.decode_contents()) if markup else None
    criteria = {}
    for item in soup.select(".description__job-criteria-item"):
        k = _text(item.select_one(".description__job-criteria-subheader"))
        v = _text(item.select_one(".description__job-criteria-text"))
        if k and v:
            criteria[k] = v
    if criteria and desc:
        desc += "\n\n" + "\n".join(f"**{k}:** {v}" for k, v in criteria.items())
    return desc, criteria


def search(http: httpx.Client, cfg: dict[str, Any], keywords: str, location: str, *, remote: bool) -> Iterator[Posting]:
    days = int(cfg.get("days", 14))
    limit = int(cfg.get("max_per_query", 75))
    start = 0
    while start < limit:
        params: dict[str, Any] = {"keywords": keywords, "location": location, "f_TPR": f"r{days * 86400}", "start": start}
        if remote:
            params["f_WT"] = 2
        elif cfg.get("distance_miles"):
            params["distance"] = cfg["distance_miles"]
        html = _get(http, SEARCH, params)
        cards = parse_cards(html or "", remote_search=remote)
        if not cards:
            return
        yield from cards
        start += len(cards)
        _pause(cfg)


def search_all(cfg: dict[str, Any]) -> tuple[list[Posting], list[str]]:
    """Run all configured searches. Return unique postings (no descriptions) and error notes."""
    out: dict[str, Posting] = {}
    errors: list[str] = []
    runs = [(q, cfg.get("location", "Munich, Bavaria, Germany"), False) for q in cfg.get("queries") or []]
    runs += [(q, cfg.get("remote_location", "Germany"), True) for q in cfg.get("remote_queries") or []]
    with browser_client() as http:
        for q, loc, remote in runs:
            try:
                for p in search(http, cfg, q, loc, remote=remote):
                    out.setdefault(p.external_id or p.url or p.title, p)
            except RateLimited as e:
                errors.append(f"LinkedIn: {e}; stopped after {len(out)} postings. The next run tries again.")
                break
            except httpx.HTTPError as e:
                log.warning("linkedin query %r failed: %s", q, e)
            _pause(cfg)
    return list(out.values()), errors


def fetch_description(http: httpx.Client, cfg: dict[str, Any], job_id: str) -> Optional[str]:
    _pause(cfg)
    html = _get(http, DETAIL.format(id=job_id))
    return parse_detail(html)[0] if html else None
