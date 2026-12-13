import json
from pathlib import Path

from sqlmodel import select

from app import db
from app.discovery.ats import parse_ashby, parse_greenhouse, parse_lever
from app.discovery.base import Posting
from app.discovery.manual import detect_ats
from app.discovery.store import RunResult, get_or_create_company, mark_closed, passes_filters, upsert_posting
from app.models import Job

FIX = Path(__file__).parent / "fixtures"


def test_parse_fixtures():
    gh = json.loads((FIX / "greenhouse.json").read_text())["jobs"][0]
    p = parse_greenhouse(gh, "anthropic", "Anthropic")
    assert p.title and p.external_id and p.url.startswith("https://")
    assert p.description_md and "<p>" not in p.description_md and "&lt;" not in p.description_md
    assert p.dedupe_key == f"greenhouse:anthropic:{p.external_id}"

    lv = json.loads((FIX / "lever.json").read_text())[0]
    p = parse_lever(lv, "palantir", "Palantir")
    assert p.title and p.posted_at is not None and p.description_md

    ab = json.loads((FIX / "ashby.json").read_text())["jobs"][0]
    p = parse_ashby(ab, "openai", "OpenAI")
    assert p.title and p.url and p.description_md


def test_detect_ats_urls():
    assert detect_ats("https://job-boards.greenhouse.io/anthropic/jobs/5456619008") == ("greenhouse", "anthropic", "5456619008")
    assert detect_ats("https://jobs.lever.co/palantir/6ed76ce8-4156-4b60-b120-403538bd66cd")[0] == "lever"
    assert detect_ats("https://jobs.ashbyhq.com/openai/8fb1615c-34bf-47c4-a1d1-b7b2f836bbd3")[0] == "ashby"
    assert detect_ats("https://example.com/careers/123") is None


def test_filters():
    search = {"keywords": ["engineer"], "exclude_keywords": ["senior staff"], "locations": ["munich"],
              "allow_remote": True, "remote_regions": ["europe"]}
    assert not passes_filters(Posting(source="x", company="X", title="Engineer", location="Remote-Friendly, United States", remote=True), search)
    assert passes_filters(Posting(source="x", company="X", title="Engineer", location="Remote, Europe", remote=True), search)
    mk = lambda **kw: Posting(source="lever", company="X", **{"title": "Software Engineer", "location": "Munich", **kw})
    assert passes_filters(mk(), search)
    assert not passes_filters(mk(title="Accountant"), search)
    assert not passes_filters(mk(location="Paris"), search)
    assert passes_filters(mk(location="Remote", remote=True), search)
    assert not passes_filters(mk(location="Paris", remote=True), search)  # region not in remote_regions
    assert not passes_filters(mk(title="Senior Staff Engineer"), search)


def test_dedupe_alert_then_ats_and_close():
    with db.session() as s:
        c = get_or_create_company(s, "Acme")
        alert = Posting(source="linkedin_alert", company="Acme", title="Backend Engineer (m/w/d)", url="https://www.linkedin.com/jobs/view/1")
        j1, created1 = upsert_posting(s, alert, c)
        ats = Posting(source="greenhouse", company="Acme", title="Backend Engineer", external_id="42", ats_slug="acme",
                      url="https://job-boards.greenhouse.io/acme/jobs/42", description_md="desc")
        j2, created2 = upsert_posting(s, ats, c)
        assert created1 and not created2 and j1.id == j2.id
        assert j2.source == "greenhouse" and j2.description_md == "desc"
        s.commit()
        res = RunResult()
        mark_closed(s, c, "greenhouse", set(), res)
        s.commit()
        job = s.exec(select(Job)).one()
        assert res.closed == 1 and job.closed_at is not None and job.status == "closed"


def test_word_boundaries_and_remote_regions():
    search = {"keywords": ["sre", ".net", "backend"], "exclude_keywords": ["manager"], "locations": ["munich"],
              "allow_remote": True, "remote_regions": ["germany", "emea"]}
    mk = lambda title, loc="Munich", remote=False: Posting(source="x", company="X", title=title, location=loc, remote=remote)
    assert not passes_filters(mk("Werksreiniger (m/w/d)"), search)
    assert not passes_filters(mk("IT Network Administrator"), search)
    assert passes_filters(mk("Senior .NET Entwickler (m/w/d)"), search)
    assert passes_filters(mk("SRE Team"), search)
    assert not passes_filters(mk("Backend Engineering Manager"), search)
    assert not passes_filters(mk("Backend Engineer", "Remote (US)", True), search)
    assert passes_filters(mk("Backend Engineer", "Germany (Remote)", True), search)
    assert passes_filters(mk("Backend Engineer", "Home based - EMEA", True), search)
    assert not passes_filters(mk("Backend Engineer", "Berlin, Germany"), search)


def test_linkedin_guest_pages():
    from app.discovery.linkedin import parse_cards, parse_detail

    cards = parse_cards((FIX / "linkedin_search.html").read_text())
    assert len(cards) == 10
    first = cards[0]
    assert first.source == "linkedin" and first.external_id == "4493035014"
    assert first.company == "Finanzen.net" and "C#/.NET" in first.title
    assert first.location == "Munich, Bavaria, Germany" and first.posted_at is not None
    assert first.url == "https://de.linkedin.com/jobs/view/senior-software-engineer-m-w-d-c%23-net-at-finanzen-net-4493035014"
    assert first.dedupe_key == "linkedin:4493035014"
    desc, criteria = parse_detail((FIX / "linkedin_detail.html").read_text())
    assert desc and "Finanzen" in desc and criteria.get("Seniority level") == "Associate"


def test_company_key_and_cross_site_dedupe():
    from app.discovery.base import company_key

    assert company_key("DiIT GmbH") == company_key("diit") == "diit"
    assert company_key("Hoffmann SE") == "hoffmann"
    assert company_key("Unknown company") == ""
    with db.session() as s:
        c1 = get_or_create_company(s, "DiIT GmbH")
        p1 = Posting(source="arbeitsagentur", company="DiIT GmbH", title="Senior .NET Entwickler (m/w/d)", external_id="1")
        j1, _ = upsert_posting(s, p1, c1)
        c2 = get_or_create_company(s, "DiIT")
        assert c2.id == c1.id
        p2 = Posting(source="linkedin", company="DiIT", title="Senior .NET Entwickler (w/m/d)", external_id="99")
        j2, created = upsert_posting(s, p2, c2)
        assert not created and j2.id == j1.id


def test_arbeitnow_posting():
    from app.discovery.arbeitnow import to_posting

    p = to_posting({"slug": "backend-dev-munich-1", "company_name": "Acme GmbH", "title": "Backend Developer (m/w/d)",
                    "description": "<p>C# and <b>AWS</b></p>", "remote": False, "url": "https://www.arbeitnow.com/jobs/x",
                    "location": "München", "created_at": 1795611667})
    assert p.dedupe_key == "arbeitnow:backend-dev-munich-1" and "**AWS**" in p.description_md
    assert passes_filters(p, {"keywords": ["backend"], "locations": ["münchen"]})


def test_workday_country_facet_and_location():
    from app.discovery import bigtech

    nested = [{"facetParameter": "locationMainGroup", "values": [
        {"facetParameter": "locationHierarchy1", "values": [{"descriptor": "Germany", "id": "DE", "count": 3}]},
        {"facetParameter": "locations", "values": [{"descriptor": "Germany, Munich", "id": "MUC", "count": 2}]}]}]
    assert bigtech._wd_country_facet(nested, "Germany") == ("locationHierarchy1", ["DE"])
    sites_only = [{"facetParameter": "locations", "values": [
        {"descriptor": "Berlin, Germany", "id": "B"}, {"descriptor": "Munich, Germany", "id": "M"},
        {"descriptor": "Paris, France", "id": "P"}]}]
    assert bigtech._wd_country_facet(sites_only, "Germany") == ("locations", ["B", "M"])
    assert bigtech._wd_country_facet(sites_only, "Spain") is None
    assert bigtech._wd_location("/job/Germany-Munich/Engineer_JR1", "2 Locations") == "Germany, Munich"
    assert bigtech._wd_location("/job/x/Engineer_JR1", "Germany,   Munich") == "Germany, Munich"


def test_google_row_parsing():
    from app.discovery import bigtech

    row = ["123", "Software Engineer, Cloud", "https://x", [None, "<ul><li>Build APIs</li></ul>"],
           [None, "<ul><li>5 years Java</li></ul>"], "c", None, "Google", "en-US",
           [["Zürich, Switzerland", [], "Zürich"], ["Munich, Germany", [], "Munich"]],
           [None, "<p>About</p>"], [2], [1794332386, 0]]
    p = bigtech.parse_google(row, "Germany", "Google")
    assert p.external_id == "123" and p.location == "Munich, Germany"
    assert "Build APIs" in p.description_md and "5 years Java" in p.description_md
    assert p.url.endswith("/123-software-engineer-cloud") and p.posted_at.year == 2026


def test_apple_embedded_data():
    import json as _json

    from app.discovery import bigtech

    data = {"loaderData": {"search": {"totalRecords": 1, "searchResults": []}}}
    page = "<script>window.__staticRouterHydrationData = JSON.parse(" + _json.dumps(_json.dumps(data)) + ");</script>"
    assert bigtech._apple_data(page)["search"]["totalRecords"] == 1
