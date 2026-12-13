"""Run inside the Hermes Python environment: one tool-free completion through Hermes provider routing.

Uses Hermes' own provider clients and stored logins. It does not start the agent loop: no tools, memory,
skills, SOUL.md or project rule files are loaded, so job postings and e-mails cannot trigger agent actions.

* ``provider`` set: Hermes' provider client for exactly that provider (no fallback to other providers).
* ``provider`` empty: Hermes' auxiliary routing for the main model, including its configured fallbacks.

Protocol: one JSON request on stdin; one JSON line on stdout, written last. Errors are a category only and
never include provider messages, prompts, credentials or URLs. This file must not import ``app``.
"""
import json
import os
import sys


def _load_hermes_env() -> None:
    # Hermes keeps API keys in $HERMES_HOME/.env. Load them without overriding the caller's environment.
    try:
        from hermes_cli.env_loader import load_hermes_dotenv  # type: ignore
        load_hermes_dotenv()
        return
    except Exception:
        pass
    home = os.environ.get('HERMES_HOME') or os.path.join(os.path.expanduser('~'), '.hermes')
    try:
        with open(os.path.join(home, '.env'), encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.removeprefix('export ').split('=', 1)
                key, value = key.strip(), value.strip().strip('"').strip("'")
                if key and value:
                    os.environ.setdefault(key, value)
    except OSError:
        pass


def _category(exc: BaseException) -> str:
    status = getattr(exc, 'status_code', None) or getattr(getattr(exc, 'response', None), 'status_code', None)
    name = type(exc).__name__
    if isinstance(status, int):
        if status == 429:
            return 'rate_limited'
        if status in (401, 403):
            return 'auth'
        if status == 404:
            return 'model_not_found'
        return f'http_{status}'
    if 'Timeout' in name:
        return 'timeout'
    if 'RateLimit' in name:
        return 'rate_limited'
    if 'Connection' in name:
        return 'connection'
    if 'Unavailable' in name or 'NotFound' in name:
        return 'no_provider'
    return 'provider_error'


def _complete(req: dict):
    provider = (req.get('provider') or '').strip() or None
    model = (req.get('model') or '').strip() or None
    timeout = float(req.get('timeout') or 240)
    messages = req['messages']
    effort = (req.get('reasoning_effort') or '').strip().lower() or None
    # Hermes' reasoning config: Anthropic clients map it to thinking/effort, others forward it.
    reasoning = {'enabled': True, 'effort': effort} if effort else None
    if provider:
        from agent.auxiliary_client import resolve_provider_client  # type: ignore
        client, resolved = resolve_provider_client(provider, model)
        if client is None:
            raise LookupError('no_provider')
        extra = {'extra_body': {'reasoning': reasoning}} if reasoning else {}
        resp = client.chat.completions.create(model=resolved or model, messages=messages, timeout=timeout, **extra)
        return resp, {'provider': provider, 'model': resolved or model or ''}
    from agent.auxiliary_client import call_llm  # type: ignore
    route: dict = {}
    resp = call_llm(None, model=model, messages=messages, tools=None, timeout=timeout, route_info=route,
                    reasoning_config=reasoning)
    return resp, {'provider': route.get('provider', ''), 'model': route.get('model', ''),
                  'fallback': bool(route.get('fallback_label'))}


def main() -> int:
    out = sys.stdout
    # Hermes may log or print while resolving routes; keep stdout for the single result line.
    sys.stdout = sys.stderr
    try:
        req = json.load(sys.stdin)
        if not isinstance(req.get('messages'), list) or not all(isinstance(m, dict) for m in req['messages']):
            raise ValueError
    except Exception:
        out.write(json.dumps({'ok': False, 'error': 'bad_request'}) + '\n')
        return 2
    _load_hermes_env()
    try:
        import agent.auxiliary_client  # type: ignore  # noqa: F401
    except Exception:
        out.write(json.dumps({'ok': False, 'error': 'hermes_import'}) + '\n')
        return 3
    try:
        resp, route = _complete(req)
        choice = resp.choices[0]
        msg = choice.message
        result = {
            'ok': True,
            'content': msg.content if isinstance(msg.content, str) else None,
            'finish_reason': getattr(choice, 'finish_reason', None),
            'tool_calls': bool(getattr(msg, 'tool_calls', None) or getattr(msg, 'function_call', None)),
            'route': route,
        }
    except LookupError:
        result = {'ok': False, 'error': 'no_provider'}
    except BaseException as exc:  # noqa: BLE001 - every failure is reported as a category only
        result = {'ok': False, 'error': _category(exc)}
    out.write(json.dumps(result) + '\n')
    out.flush()
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
