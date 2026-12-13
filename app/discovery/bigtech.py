"""Career sites of large employers that do not use Greenhouse, Lever or Ashby.

- workday: any company on Workday (NVIDIA, Intel, Salesforce, Cisco, Adobe …). Public JSON API.
  slug = "<tenant>.<wdN>/<site>", for example "nvidia.wd5/NVIDIAExternalCareerSite".
- amazon:  amazon.jobs search JSON. slug = ISO-3 country code, for example "DEU".
- apple:   jobs.apple.com search pages (the data is embedded as JSON). slug = location id, e.g. "germany-DEU".
- google:  google.com/about/careers search pages (embedded JSON). slug = location name, e.g. "Germany".

Each fetcher returns every posting in that country, so jobs that disappear are marked closed.
Microsoft and Meta block plain HTTP clients; their jobs come in through the LinkedIn search.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

import httpx

from app.discovery.base import FetchError, Posting, html_to_md, is_remote_text, parse_dt

BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0 Safari/537.36")
MAX_PAGES = 60  # safety stop


def _client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(30.0), follow_redirects=True,
                        headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})


# ---------- Workday ----------

def _wd_parts(slug: str) -> tuple[str, str, str]:
    m = re.fullmatch(r"([a-z0-9-]+)\.(wd\d+)/([A-Za-z0-9_-]+)", (slug or "").strip())
    if not m:
        raise FetchError(f"Workday slug must look like 'tenant.wd5/Site', got {slug!r}")
    tenant, wd, site = m.groups()
    return f"https://{tenant}.{wd}.myworkdayjobs.com", tenant, site


def _wd_country_facet(facets: list[dict[str, Any]], country: str) -> Optional[tuple[str, list[str]]]:
    """Find the facet values for a country. Workday tenants name these facets differently:
    some have a "Germany" country value, others only sites such as "Germany, Munich"."""
    exact, partial = None, {}
    word = re.compile(rf"\b{re.escape(country)}\b", re.I)
    stack = list(facets)
    while stack:
        f = stack.pop()
        param = f.get("facetParameter") or ""
        for v in f.get("values") or []:
            if "facetParameter" in v:
                stack.append(v)
                continue
            name = (v.get("descriptor") or "").strip()
            if name.lower() == country.lower():
                score = 2 if "country" in param.lower() or "hierarchy" in param.lower() else 1
                if not exact or score > exact[0]:
                    exact = (score, param, [v["id"]])
            elif word.search(name) and "location" in param.lower():
                partial.setdefault(param, []).append(v["id"])
    if exact:
        return exact[1], exact[2]
    if partial:
        param = max(partial, key=lambda k: len(partial[k]))
        return param, partial[param]
    return None


def _wd_location(path: str, text: str) -> str:
    # externalPath: /job/Germany-Munich/Title_JR123 → "Germany, Munich"
    m = re.match(r"/job/([^/]+)/", path or "")
    loc = m.group(1).replace("-", " ").strip() if m else ""
    if loc and " " in loc:
        first, rest = loc.split(" ", 1)
        loc = f"{first}, {rest}"
    if text and not re.match(r"^\d+ Locations?$", text):
        loc = text
    return " ".join(loc.split())


def fetch_workday(slug: str, company: str, http: Optional[httpx.Client] = None, country: str = "Germany") -> list[Posting]:
    base, tenant, site = _wd_parts(slug)
    api = f"{base}/wday/cxs/{tenant}/{site}/jobs"
    with (http or _client()) as c:
        r = c.post(api, json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""})
        if r.status_code in (404, 422):
            raise FetchError(f"Workday site '{slug}' not found")
        r.raise_for_status()
        facet = _wd_country_facet(r.json().get("facets") or [], country)
        if not facet:
            return []  # no jobs in that country
        applied = {facet[0]: facet[1]}
        out: list[Posting] = []
        offset, total = 0, None
        for _ in range(MAX_PAGES):
            r = c.post(api, json={"appliedFacets": applied, "limit": 20, "offset": offset, "searchText": ""})
            r.raise_for_status()
            data = r.json()
            if total is None:
                total = data.get("total") or 0
            rows = data.get("jobPostings") or []
            for j in rows:
                path = j.get("externalPath") or ""
                req = (j.get("bulletFields") or [path.rsplit("_", 1)[-1]])[0]
                loc = _wd_location(path, j.get("locationsText") or "")
                out.append(Posting(
                    source="workday", company=company, title=(j.get("title") or "").strip(),
                    external_id=f"{tenant}:{req}", ats_slug=slug,
                    url=f"{base}/{site}{path}" if path else None,
                    location=loc, remote=is_remote_text(loc, j.get("remoteType")),
                    extra={"api": f"{base}/wday/cxs/{tenant}/{site}{path}"},
                ))
            offset += len(rows)
            if not rows or offset >= total:
                break
        if total and len(out) < total * 0.9:
            raise FetchError(f"Workday '{slug}': got {len(out)} of {total} jobs")
        return out


def describe_workday(p: Posting, http: Optional[httpx.Client] = None) -> Optional[str]:
    api = p.extra.get("api")
    if not api:
        return None
    with (http or _client()) as c:
        r = c.get(api, headers={"Accept": "application/json"})
        r.raise_for_status()
        info = r.json().get("jobPostingInfo") or {}
    locs = [info.get("location")] + list(info.get("additionalLocations") or [])
    p.location = " / ".join(l for l in locs if l) or p.location
    p.remote = p.remote or is_remote_text(p.location)
    p.posted_at = p.posted_at or parse_dt(info.get("startDate"))
    return html_to_md(info.get("jobDescription"))


# ---------- Amazon ----------

AMAZON = "https://www.amazon.jobs/en/search.json"


def fetch_amazon(slug: str, company: str, http: Optional[httpx.Client] = None) -> list[Posting]:
    country = (slug or "DEU").upper()
    out: list[Posting] = []
    with (http or _client()) as c:
        offset, total = 0, None
        for _ in range(MAX_PAGES):
            r = c.get(AMAZON, params={"country": country, "result_limit": 100, "offset": offset, "sort": "recent"})
            r.raise_for_status()
            data = r.json()
            total = data.get("hits", 0) if total is None else total
            rows = data.get("jobs") or []
            for j in rows:
                parts = [j.get("description") or ""]
                for key, head in (("basic_qualifications", "Basic qualifications"),
                                  ("preferred_qualifications", "Preferred qualifications")):
                    if j.get(key):
                        parts.append(f"<h3>{head}</h3><p>{j[key]}</p>")
                loc = j.get("normalized_location") or j.get("location")
                out.append(Posting(
                    source="amazon", company=company, title=(j.get("title") or "").strip(),
                    external_id=str(j.get("id_icims") or j.get("id")), ats_slug=country,
                    url="https://www.amazon.jobs" + (j.get("job_path") or ""),
                    location=loc, remote=is_remote_text(loc, j.get("title")),
                    description_md=html_to_md("".join(parts)),
                    department=j.get("job_category") or j.get("business_category"),
                    posted_at=parse_dt(_us_date(j.get("posted_date"))),
                ))
            offset += len(rows)
            if not rows or offset >= total:
                break
    if total and len(out) < total * 0.9:
        raise FetchError(f"Amazon: got {len(out)} of {total} jobs")
    return out


def _us_date(text: Optional[str]) -> Optional[str]:
    from datetime import datetime

    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime((text or "").strip(), fmt).date().isoformat()
        except ValueError:
            pass
    return None


# ---------- Apple ----------

APPLE_SEARCH = "https://jobs.apple.com/en-us/search"
APPLE_DETAIL = "https://jobs.apple.com/en-us/details/{id}/{slug}"
_HYDRATION = re.compile(r"__staticRouterHydrationData\s*=\s*JSON\.parse\((\".*?\")\);", re.S)


def _apple_data(html_text: str) -> dict[str, Any]:
    m = _HYDRATION.search(html_text)
    if not m:
        raise FetchError("Apple page has no embedded job data (the page layout changed)")
    return json.loads(json.loads(m.group(1))).get("loaderData") or {}


def fetch_apple(slug: str, company: str, http: Optional[httpx.Client] = None) -> list[Posting]:
    location = slug or "germany-DEU"
    out: list[Posting] = []
    with (http or _client()) as c:
        total = None
        for page in range(1, MAX_PAGES + 1):
            r = c.get(APPLE_SEARCH, params={"location": location, "page": page, "sort": "newest"})
            r.raise_for_status()
            data = _apple_data(r.text).get("search") or {}
            total = data.get("totalRecords", 0) if total is None else total
            rows = data.get("searchResults") or []
            for j in rows:
                if j.get("type") == "PIPE" or (j.get("team") or {}).get("teamCode") == "APPST":
                    continue  # Apple Store retail pools
                locs = [l.get("name") for l in j.get("locations") or [] if l.get("name")]
                loc = " / ".join(locs)
                pid = str(j.get("positionId") or j.get("id"))
                out.append(Posting(
                    source="apple", company=company, title=(j.get("postingTitle") or "").strip(),
                    external_id=pid, ats_slug=location,
                    url=APPLE_DETAIL.format(id=pid, slug=j.get("transformedPostingTitle") or "job"),
                    location=loc, remote=bool(j.get("homeOffice")) or is_remote_text(loc),
                    description_md=j.get("jobSummary"),
                    department=(j.get("team") or {}).get("teamName"),
                    posted_at=parse_dt(j.get("postDateInGMT")),
                ))
            if not rows or page * 20 >= total:
                break
    return out


def describe_apple(p: Posting, http: Optional[httpx.Client] = None) -> Optional[str]:
    with (http or _client()) as c:
        r = c.get(p.url)
        r.raise_for_status()
    jd = (_apple_data(r.text).get("jobDetails") or {}).get("jobsData") or {}
    parts = []
    for key, head in (("jobSummary", "Summary"), ("description", "Description"),
                      ("minimumQualifications", "Minimum qualifications"),
                      ("preferredQualifications", "Preferred qualifications")):
        if jd.get(key):
            parts.append(f"### {head}\n\n{jd[key].strip()}")
    return "\n\n".join(parts) or None


# ---------- Google ----------

GOOGLE_SEARCH = "https://www.google.com/about/careers/applications/jobs/results"
_GOOGLE_DS1 = re.compile(r"AF_initDataCallback\(\{key: 'ds:1'.*?data:(.*?), sideChannel", re.S)


def _g(row: list[Any], i: int) -> Any:
    return row[i] if len(row) > i else None


def _g_html(x: Any) -> str:
    return x[1] if isinstance(x, list) and len(x) > 1 and isinstance(x[1], str) else ""


def parse_google(row: list[Any], location: str, company: str) -> Posting:
    jid, title = str(row[0]), (row[1] or "").strip()
    locs = [l[0] for l in (_g(row, 9) or []) if isinstance(l, list) and l]
    here = [l for l in locs if location.lower() in l.lower()] or locs
    parts = [("About the job", _g_html(_g(row, 10))), ("Responsibilities", _g_html(_g(row, 3))),
             ("Qualifications", _g_html(_g(row, 4)))]
    desc = "".join(f"<h3>{h}</h3>{t}" for h, t in parts if t)
    ts = _g(row, 12)
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return Posting(
        source="google", company=_g(row, 7) or company, title=title, external_id=jid, ats_slug=location,
        url=f"{GOOGLE_SEARCH}/{jid}-{slug}",
        location=" / ".join(here), remote=is_remote_text(*here),
        description_md=html_to_md(desc),
        posted_at=parse_dt(ts[0]) if isinstance(ts, list) and ts and ts[0] else None,
    )


def fetch_google(slug: str, company: str, http: Optional[httpx.Client] = None) -> list[Posting]:
    location = slug or "Germany"
    out: list[Posting] = []
    with (http or _client()) as c:
        total = None
        for page in range(1, MAX_PAGES + 1):
            r = c.get(GOOGLE_SEARCH, params={"location": location, "page": page})
            r.raise_for_status()
            m = _GOOGLE_DS1.search(r.text)
            if not m:
                raise FetchError("Google page has no embedded job data (the page layout changed)")
            data = json.loads(m.group(1))
            rows = data[0] or []
            if total is None:
                total = data[2] if len(data) > 2 and isinstance(data[2], int) else 0
            out += [parse_google(row, location, company) for row in rows if row]
            if not rows or len(out) >= total:
                break
    return out


FETCHERS = {"workday": fetch_workday, "amazon": fetch_amazon, "apple": fetch_apple, "google": fetch_google}
DESCRIBERS = {"workday": describe_workday, "apple": describe_apple}
