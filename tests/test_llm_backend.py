import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from app import config

SCHEMA = {"type": "object", "properties": {"label": {"enum": ["sample"]}},
          "required": ["label"], "additionalProperties": False}


@pytest.fixture
def endpoint(monkeypatch):
    seen = []
    outputs = [('{"label":"sample"}', 200)]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['content-length'])))
            seen.append((self.path, self.headers.get('authorization'), body))
            text, status = outputs.pop(0)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps({'choices': [{'message': {'content': text},
                                                       'finish_reason': 'stop'}]}).encode())

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv('JT_LLM_BACKEND', 'openai')
    monkeypatch.setenv('JT_LLM_BASE_URL', f'http://127.0.0.1:{server.server_port}/v1')
    monkeypatch.setenv('JT_LLM_API_KEY', 'unit-key')
    monkeypatch.setenv('JT_LLM_SMART_MODEL', 'test-smart')
    monkeypatch.setenv('JT_LLM_REASONING_EFFORT', '')
    try:
        yield seen, outputs
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_openai_compatible_sends_only_current_messages(endpoint):
    from app.llm import backend
    seen, _ = endpoint
    assert backend.run_json('Synthetic task', SCHEMA, smart=True) == {'label': 'sample'}
    [(path, authorization, body)] = seen
    assert path == '/v1/chat/completions'
    assert authorization == 'Bearer unit-key'
    assert body['model'] == 'test-smart'
    assert 'tools' not in body and 'functions' not in body
    assert [m['role'] for m in body['messages']] == ['system', 'user']
    assert body['messages'][1]['content'] == 'Synthetic task'
    assert 'additionalProperties' in body['messages'][0]['content']


@pytest.mark.parametrize('bad', ['{}', '{"label":"private-value"}', '{"label":"sample","pii":true}',
                                 '{"label":"private-value","label":"sample"}', 'null', '```json\n{}\n```',
                                 '{"n":NaN}', '{"n":1e9999}'])
def test_invalid_results_are_rejected_without_echo(endpoint, bad):
    from app.llm import backend
    endpoint[1][:] = [(bad, 200)]
    with pytest.raises(backend.LLMError) as err:
        backend.run_json('private-prompt', SCHEMA if '"n"' not in bad else {'type':'object'}, model='fast')
    assert all(value not in str(err.value) for value in ('private-value', 'private-prompt', 'unit-key'))


def test_connection_error_does_not_expose_url(endpoint, monkeypatch):
    from app.llm import backend
    monkeypatch.setenv('JT_LLM_BASE_URL', 'invalid://private-host')
    with pytest.raises(backend.LLMError) as err:
        backend.run_json('private-prompt', SCHEMA, model='fast')
    assert 'private-host' not in str(err.value)


def test_retry_returns_only_valid_second_result(endpoint):
    from app.llm import backend
    endpoint[1].insert(0, ('{}', 200))
    assert backend.run_json('test', SCHEMA, model='fast', retries=1) == {'label':'sample'}
    assert len(endpoint[0]) == 2

# --- Hermes backend: a fake "Hermes Python" records the request and replies like hermes_runner.py ---

FAKE = """#!/bin/sh
cat > "$JT_FAKE_DIR/request.json"
printf '%s\\n' "$*" > "$JT_FAKE_DIR/argv"
pwd > "$JT_FAKE_DIR/cwd"
env > "$JT_FAKE_DIR/env"
[ -n "$JT_FAKE_SLEEP" ] && sleep "$JT_FAKE_SLEEP"
printf 'noise on stdout from hermes\\n'
cat "$JT_FAKE_DIR/reply.json"
"""


@pytest.fixture
def hermes(tmp_path, monkeypatch):
    fake = tmp_path / 'python3'
    fake.write_text(FAKE)
    fake.chmod(0o755)
    monkeypatch.setenv('JT_FAKE_DIR', str(tmp_path))
    monkeypatch.setenv('JT_LLM_BACKEND', 'hermes')
    monkeypatch.setenv('JT_LLM_HERMES_PYTHON', str(fake))
    monkeypatch.setenv('JT_LLM_API_KEY', 'direct-only-secret')
    monkeypatch.setenv('HERMES_SESSION_ID', 'chat-session-123')
    # Independent of the user's config/settings.yaml.
    for key in ('PROVIDER', 'FAST_MODEL', 'SMART_MODEL', 'REASONING_EFFORT'):
        monkeypatch.setenv('JT_LLM_' + key, '')

    def reply(obj):
        (tmp_path / 'reply.json').write_text(json.dumps(obj))
    reply({'ok': True, 'content': '{"label":"sample"}', 'finish_reason': 'stop', 'tool_calls': False,
           'route': {'provider': 'xai-oauth', 'model': 'grok-test'}})

    def request():
        return json.loads((tmp_path / 'request.json').read_text())
    return reply, request, tmp_path


def test_hermes_backend_is_default_and_tool_free(hermes, monkeypatch):
    from app.llm import backend
    monkeypatch.delenv('JT_LLM_BACKEND')
    monkeypatch.setenv('JT_LLM_PROVIDER', 'xai-oauth')
    monkeypatch.setenv('JT_LLM_SMART_MODEL', 'grok-test')
    reply, request, tmp = hermes
    assert backend.run_json('Synthetic task', SCHEMA, smart=True) == {'label': 'sample'}
    req = request()
    assert req['provider'] == 'xai-oauth' and req['model'] == 'grok-test'
    assert 'tools' not in req
    assert [m['role'] for m in req['messages']] == ['system', 'user']
    assert req['messages'][1]['content'] == 'Synthetic task'
    argv = (tmp / 'argv').read_text().split()
    assert argv[:2] == ['-I', '-B'] and argv[2].endswith('hermes_runner.py')
    # The direct-endpoint secret is not handed to Hermes, and Hermes does not run in the project tree.
    assert 'direct-only-secret' not in (tmp / 'env').read_text()
    assert 'chat-session-123' not in (tmp / 'env').read_text()
    from pathlib import Path
    assert Path((tmp / 'cwd').read_text().strip()).name.startswith('jt-llm-')


def test_reasoning_effort_is_passed_only_when_set(hermes, monkeypatch):
    from app.llm import backend
    reply, request, _ = hermes
    backend.run_json('Synthetic task', SCHEMA)
    assert request().get('reasoning_effort') is None
    monkeypatch.setenv('JT_LLM_REASONING_EFFORT', 'Medium')
    backend.run_json('Synthetic task', SCHEMA)
    assert request()['reasoning_effort'] == 'medium'
    monkeypatch.setenv('JT_LLM_REASONING_EFFORT', 'extreme')
    with pytest.raises(backend.LLMError, match='reasoning_effort'):
        backend.run_json('Synthetic task', SCHEMA)


def test_direct_endpoint_gets_openai_reasoning_effort(endpoint, monkeypatch):
    from app.llm import backend
    seen, _ = endpoint
    monkeypatch.setenv('JT_LLM_REASONING_EFFORT', 'high')
    backend.run_json('Synthetic task', SCHEMA, smart=True)
    assert seen[-1][2]['reasoning_effort'] == 'high'


def test_hermes_empty_provider_and_model_use_hermes_main_model(hermes):
    from app.llm import backend
    reply, request, _ = hermes
    backend.run_json('x', SCHEMA)
    assert request()['provider'] is None and request()['model'] is None


@pytest.mark.parametrize('bad', [
    {'ok': True, 'content': '{"label":"sample"}', 'finish_reason': 'tool_calls', 'tool_calls': True},
    {'ok': True, 'content': '{"label":"sample"}', 'finish_reason': 'length', 'tool_calls': False},
    {'ok': True, 'content': None, 'finish_reason': 'stop', 'tool_calls': False},
    {'ok': True, 'content': '{"label":"private-value"}', 'finish_reason': 'stop', 'tool_calls': False},
])
def test_hermes_rejects_unusable_answers(hermes, bad):
    from app.llm import backend
    hermes[0](bad)
    with pytest.raises(backend.LLMError) as err:
        backend.run_json('private-prompt', SCHEMA)
    assert 'private' not in str(err.value)


def test_hermes_error_category_is_reported_without_details(hermes):
    from app.llm import backend
    hermes[0]({'ok': False, 'error': 'rate_limited'})
    with pytest.raises(backend.LLMError, match='rate_limited'):
        backend.run_json('x', SCHEMA)


def test_hermes_timeout_kills_the_call(hermes, monkeypatch):
    from app.llm import backend
    monkeypatch.setenv('JT_FAKE_SLEEP', '5')
    monkeypatch.setattr(backend, 'HERMES_GRACE_SECONDS', 0)
    with pytest.raises(backend.LLMError, match='timed out'):
        backend.run_json('x', SCHEMA, timeout=0.5)


def test_missing_hermes_python_is_a_clear_error(hermes, monkeypatch, tmp_path):
    from app.llm import backend
    monkeypatch.setenv('JT_LLM_HERMES_PYTHON', str(tmp_path / 'missing-python'))
    with pytest.raises(backend.LLMError, match='Hermes Python'):
        backend.run_json('x', SCHEMA)


def test_hermes_python_found_from_install_facts(tmp_path, monkeypatch):
    from app.llm import backend
    venv = tmp_path / 'env' / 'venv'
    (venv / 'bin').mkdir(parents=True)
    (venv / 'bin' / 'python3').write_text('')
    inst = tmp_path / 'home' / 'installs' / 'abc'
    inst.mkdir(parents=True)
    (inst / 'facts.json').write_text(json.dumps({'packages': {'venv': {'environment': str(venv)}}}))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('JT_LLM_HERMES_PYTHON', raising=False)
    assert backend.hermes_python({}) == str(venv / 'bin' / 'python3')


def test_runner_does_not_import_the_app():
    from pathlib import Path
    src = (Path(__file__).parent.parent / 'app' / 'llm' / 'hermes_runner.py').read_text()
    assert 'from app' not in src and 'import app' not in src
    assert 'tools=None' in src
