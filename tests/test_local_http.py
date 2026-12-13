import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.mark.parametrize('url,headers,expected', [
    ('http://127.0.0.1:8766', {}, 200),
    ('http://localhost:8766', {'Origin': 'http://localhost:8766'}, 200),
    ('http://127.0.0.1:8766', {'Origin': 'https://unrelated.example'}, 403),
    ('http://localhost:8766', {'Origin': 'http://localhost:8765'}, 403),
    ('http://localhost:8766', {'Sec-Fetch-Site': 'cross-site'}, 403),
    ('http://untrusted.example', {}, 403),
])
def test_local_tracker_post(url, headers, expected):
    from app.web.local_http import local_only
    app = FastAPI()
    app.middleware('http')(local_only)
    @app.post('/change')
    def change():
        return {'ok': True}
    assert TestClient(app, base_url=url).post('/change', headers=headers).status_code == expected
