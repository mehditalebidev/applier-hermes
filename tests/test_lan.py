"""Phone/LAN access: private-network peers with the access key; everything else stays loopback-only."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config


@pytest.fixture
def lan(monkeypatch, tmp_path):
    from app.web import lan
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    settings = config.settings()
    settings['server'] |= {'lan_access': True}
    monkeypatch.setattr(config, 'settings', lambda: settings)
    return lan, settings


def app_():
    from app.web.local_http import local_only
    app = FastAPI()
    app.middleware('http')(local_only)

    @app.get('/jobs')
    def jobs():
        return {'ok': True}

    @app.post('/change')
    def change():
        return {'ok': True}

    @app.get('/api/applier-hermes/v1/info')
    def api():
        return {'ok': True}
    return app


def phone(peer='192.168.0.50'):
    return TestClient(app_(), base_url='http://192.168.0.123:8766', client=(peer, 50000), follow_redirects=False)


def test_lan_is_refused_when_off(monkeypatch):
    settings = config.settings()
    settings['server'] |= {'lan_access': False}
    monkeypatch.setattr(config, 'settings', lambda: settings)
    assert phone().get('/jobs').status_code == 403


def test_key_link_sets_cookie_and_strips_key(lan):
    mod, _ = lan
    key = mod.access_key()
    c = phone()
    assert c.get('/jobs').status_code == 401
    assert c.get('/jobs?key=wrong').status_code == 401
    r = c.get(f'/jobs?key={key}&x=1')
    assert r.status_code == 303 and r.headers['location'] == '/jobs?x=1'
    assert 'httponly' in r.headers['set-cookie'].lower() and key in r.headers['set-cookie']
    assert c.get('/jobs').json() == {'ok': True}
    assert c.post('/change', headers={'Origin': 'http://192.168.0.123:8766'}).status_code == 200
    assert c.post('/change', headers={'Origin': 'http://evil.test'}).status_code == 403


def test_public_peers_and_agent_api_are_refused_even_with_key(lan):
    mod, _ = lan
    key = mod.access_key()
    assert phone('8.8.8.8').get(f'/jobs?key={key}').status_code == 403
    c = phone()
    c.get(f'/jobs?key={key}')
    assert c.get('/api/applier-hermes/v1/info').status_code == 403


def test_loopback_needs_no_key(lan):
    c = TestClient(app_(), base_url='http://127.0.0.1:8766', client=('127.0.0.1', 50000))
    assert c.get('/jobs').status_code == 200


def test_key_is_private_and_stable(lan):
    mod, _ = lan
    k = mod.access_key()
    assert len(k) >= 30 and mod.access_key() == k
    assert (config.DATA_DIR / 'lan-access.key').stat().st_mode & 0o077 == 0
    assert mod.access_key(rotate=True) != k


def test_link_uses_the_lan_address(lan, monkeypatch):
    mod, _ = lan
    monkeypatch.setattr(mod, 'lan_ips', lambda: ['192.168.0.123'])
    assert mod.links()[0].startswith('http://192.168.0.123:8766/?key=')
