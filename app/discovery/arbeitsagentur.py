"""Bundesagentur für Arbeit job search (public API of jobsuche.arbeitsagentur.de).

Search by keyword and place; fetch full descriptions only for new jobs that pass the filters.
Private recruiting agencies (pav) and temp work (zeitarbeit) are excluded by default.
"""
from __future__ import annotations

import base64
import logging
from typing import Any, Iterator, Optional

import httpx

from app.discovery.base import Posting, client, parse_dt

log = logging.getLogger(__name__)

BASE = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
SEARCH = BASE + "/pc/v6/jobs"
DETAIL = BASE + "/pc/v4/jobdetails/{b64}"
HEADERS = {"X-API-Key": "jobboerse-jobsuche"}   # public key used by the official web app
WEB_URL = "https://www.arbeitsagentur.de/jobsuche/jobdetail/{refnr}"


def _location(item: dict[str, Any]) -> Optional[str]:
    locs = item.get("stellenlokationen") or []
    if not locs and item.get("arbeitsort"):
        locs = [{"adresse": item["arbeitsort"]}]
    names = []
    for loc in locs:
        a = loc.get("adresse") or {}
        if a.get("ort"):
            names.append(f"{a['ort']}, {(a.get('land') or 'Deutschland').title()}")
    return " / ".join(dict.fromkeys(names)) or None


def to_posting(item: dict[str, Any]) -> Posting:
    refnr = item["referenznummer"]
    return Posting(
        source="arbeitsagentur",
        company=(item.get("firma") if item.get("firma") not in (None, "", "null") else "Unknown company").strip(),
        title=(item.get("stellenangebotsTitel") or item.get("titel") or item.get("beruf") or "").strip(),
        external_id=refnr,
        url=item.get("externeURL") or WEB_URL.format(refnr=refnr),
        location=_location(item),
        remote=False,  # "Homeoffice nach Vereinbarung" is hybrid, not remote
        posted_at=parse_dt(item.get("datumErsteVeroeffentlichung") or (item.get("veroeffentlichungszeitraum") or {}).get("von")),
        extra={"homeoffice": item.get("homeofficemoeglich"), "beruf": item.get("hauptberuf")},
    )


def search(http: httpx.Client, query: str, where: str, radius_km: int, days: int, limit: int) -> Iterator[dict[str, Any]]:
    page, seen = 1, 0
    while seen < limit:
        params = {
            "was": query, "wo": where, "umkreis": radius_km, "angebotsart": 1,
            "veroeffentlichtseit": days, "pav": "false", "zeitarbeit": "false",
            "size": min(50, limit), "page": page,
        }
        r = http.get(SEARCH, params=params, headers=HEADERS)
        r.raise_for_status()
        items = r.json().get("ergebnisliste") or r.json().get("stellenangebote") or []
        if not items:
            return
        for it in items:
            seen += 1
            yield it
        if len(items) < params["size"]:
            return
        page += 1


def fetch_description(http: httpx.Client, refnr: str) -> Optional[str]:
    b64 = base64.b64encode(refnr.encode()).decode()
    try:
        r = http.get(DETAIL.format(b64=b64), headers=HEADERS)
        if r.status_code != 200:
            return None
        d = r.json()
    except (httpx.HTTPError, ValueError):
        return None
    parts = [d.get("stellenangebotsBeschreibung") or ""]
    if d.get("verguetung"):
        parts.append(f"\n\n**Vergütung:** {d['verguetung']}")
    return "".join(parts).strip() or None


def search_all(cfg: dict[str, Any]) -> list[Posting]:
    """Run every configured query; return unique postings (without descriptions)."""
    out: dict[str, Posting] = {}
    with client() as http:
        for q in cfg.get("queries") or []:
            try:
                for item in search(http, q, cfg.get("where", "München"), int(cfg.get("radius_km", 30)),
                                   int(cfg.get("days", 30)), int(cfg.get("max_per_query", 100))):
                    if item.get("referenznummer") and item["referenznummer"] not in out:
                        out[item["referenznummer"]] = to_posting(item)
            except httpx.HTTPError as e:
                log.warning("arbeitsagentur query %r failed: %s", q, e)
    return list(out.values())
