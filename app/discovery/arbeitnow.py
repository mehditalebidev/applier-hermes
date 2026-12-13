"""Arbeitnow free job board API (jobs in Germany, newest first, 300 per page)."""
from __future__ import annotations

import logging
from typing import Any

import httpx

from app.discovery.base import Posting, client, html_to_md, parse_dt

log = logging.getLogger(__name__)

API = "https://www.arbeitnow.com/api/job-board-api"


def to_posting(item: dict[str, Any]) -> Posting:
    return Posting(
        source="arbeitnow",
        company=(item.get("company_name") or "Unknown company").strip(),
        title=(item.get("title") or "").strip(),
        external_id=item.get("slug"),
        url=item.get("url"),
        location=item.get("location") or None,
        remote=bool(item.get("remote")),
        description_md=html_to_md(item.get("description")),
        posted_at=parse_dt(item.get("created_at")),
        extra={"tags": item.get("tags"), "job_types": item.get("job_types")},
    )


def search_all(cfg: dict[str, Any]) -> tuple[list[Posting], list[str]]:
    out: list[Posting] = []
    errors: list[str] = []
    with client() as http:
        for page in range(1, int(cfg.get("max_pages", 5)) + 1):
            try:
                r = http.get(API, params={"page": page})
                r.raise_for_status()
                items = r.json().get("data") or []
            except (httpx.HTTPError, ValueError) as e:
                errors.append(f"Arbeitnow page {page}: {e}")
                break
            out += [to_posting(i) for i in items if i.get("title")]
            if not items:
                break
    return out, errors
