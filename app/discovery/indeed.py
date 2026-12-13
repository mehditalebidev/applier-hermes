"""Indeed (and optionally Glassdoor) through the python-jobspy library.

JobSpy uses the same public endpoints as the Indeed mobile app; no account is needed.
"""
from __future__ import annotations

import logging
import math
from typing import Any, Optional

from app.discovery.base import Posting, is_remote_text, parse_dt

log = logging.getLogger(__name__)


def _val(row: Any, key: str) -> Any:
    v = row.get(key)
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    s = str(v)
    return None if s in ("", "nan", "NaT", "None") else v


def _salary(row: Any) -> Optional[str]:
    lo, hi, cur, per = (_val(row, k) for k in ("min_amount", "max_amount", "currency", "interval"))
    if not (lo or hi):
        return None
    rng = "–".join(f"{int(float(x)):,}" for x in (lo, hi) if x)
    return f"{rng} {cur or ''} {('/' + str(per)) if per else ''}".strip()


def to_posting(row: Any) -> Posting:
    site = str(_val(row, "site") or "indeed")
    location = _val(row, "location")
    return Posting(
        source=site,
        company=str(_val(row, "company") or "Unknown company").strip(),
        title=str(_val(row, "title") or "").strip(),
        external_id=str(_val(row, "id") or "").replace("in-", "").replace("gd-", "") or None,
        url=_val(row, "job_url"),
        location=str(location) if location else None,
        remote=bool(_val(row, "is_remote")) or is_remote_text(str(location or "")),
        description_md=_val(row, "description"),
        salary=_salary(row),
        posted_at=parse_dt(str(_val(row, "date_posted"))) if _val(row, "date_posted") else None,
        extra={"apply_url": _val(row, "job_url_direct")},
    )


def search_all(cfg: dict[str, Any]) -> tuple[list[Posting], list[str]]:
    from jobspy import scrape_jobs  # heavy import (pandas); only when the source is on

    out: dict[str, Posting] = {}
    errors: list[str] = []
    sites = cfg.get("sites") or ["indeed"]
    for q in cfg.get("queries") or []:
        try:
            df = scrape_jobs(
                site_name=sites,
                search_term=q,
                location=cfg.get("location", "München"),
                distance=int(cfg.get("distance_miles", 20)),
                results_wanted=int(cfg.get("max_per_query", 50)),
                hours_old=int(cfg.get("days", 14)) * 24,
                country_indeed=cfg.get("country", "germany"),
                description_format="markdown",
                verbose=0,
            )
        except Exception as e:  # noqa: BLE001 - one failed query must not stop the run
            errors.append(f"Indeed {q!r}: {e}")
            continue
        for _, row in df.iterrows():
            p = to_posting(row)
            if p.title:
                out.setdefault(p.dedupe_key, p)
    return list(out.values()), errors
