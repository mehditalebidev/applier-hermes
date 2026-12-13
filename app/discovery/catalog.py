"""An honest catalog: automatic collectors versus supplementary browser-review sources.

Review sources are deliberately not registered in store.SEARCH_SOURCES. Adding a
bookmark must not silently enable scraping, upload a resume, or run an application.
"""
from urllib.parse import urlsplit

from app import config

AUTOMATIC_LINKS = {
    'arbeitsagentur': ('Arbeitsagentur', 'https://www.arbeitsagentur.de/jobsuche/'),
    'arbeitnow': ('Arbeitnow', 'https://www.arbeitnow.com/'),
    'indeed': ('Indeed', 'https://de.indeed.com/'),
    'linkedin': ('LinkedIn', 'https://www.linkedin.com/jobs/'),
}


def source_catalog() -> tuple[list[dict], list[dict]]:
    from app.discovery.store import SEARCH_SOURCES

    settings = config.settings()
    automatic = [
        {'id': key, 'name': AUTOMATIC_LINKS.get(key, (key, ''))[0],
         'url': AUTOMATIC_LINKS.get(key, (key, ''))[1], 'mode': 'automatic',
         'enabled': bool((settings.get(key) or {}).get('enabled'))}
        for key in SEARCH_SOURCES
    ]
    review = []
    for row in settings.get('discovery', {}).get('review_sources') or []:
        if not isinstance(row, dict):
            continue
        url = row.get('url')
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
                continue
        except ValueError:
            continue
        review.append({**row, 'mode': 'browser_review'})
    return automatic, review
