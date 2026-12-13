from fastapi.testclient import TestClient

from app import config
from app.main import app


def test_catalog_distinguishes_browser_review_from_automatic_sources(monkeypatch):
    from app.discovery.catalog import source_catalog
    settings = config.settings()
    settings['discovery']['review_sources'] = [
        {'id': 'hiringcafe', 'name': 'HiringCafe', 'url': 'https://hiringcafe.com/',
         'focus': 'Munich and Germany-eligible remote', 'queries': ['.NET Developer', 'AI Engineer'],
         'notes': 'Check the original employer posting before importing.'}]
    monkeypatch.setattr(config, 'settings', lambda: settings)
    automatic, review = source_catalog()
    assert {row['id'] for row in automatic} == {'arbeitsagentur', 'arbeitnow', 'indeed', 'linkedin'}
    assert review[0]['id'] == 'hiringcafe' and review[0]['mode'] == 'browser_review'
    assert not any(row['id'] == 'hiringcafe' for row in automatic)


def test_sources_page_explains_hiringcafe_is_not_an_automatic_feed():
    client = TestClient(app, base_url='http://127.0.0.1:8766')
    response = client.get('/sources')
    assert response.status_code == 200
    assert 'HiringCafe' in response.text and 'Browser review' in response.text
    assert 'https://hiringcafe.com/' in response.text
    assert 'not included in' in response.text and 'Find jobs' in response.text
    assert 'Munich' in response.text and '.NET' in response.text
    assert '/sources' in client.get('/').text


def test_review_sources_reject_unsafe_links(monkeypatch):
    from app.discovery.catalog import source_catalog
    settings = config.settings()
    settings['discovery']['review_sources'] = [
        {'id': 'unsafe', 'name': 'Unsafe', 'url': 'javascript:alert(1)'},
        {'id': 'safe', 'name': 'Safe', 'url': 'https://example.test/'}]
    monkeypatch.setattr(config, 'settings', lambda: settings)
    assert [row['id'] for row in source_catalog()[1]] == ['safe']
