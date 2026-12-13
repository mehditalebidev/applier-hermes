"""Keep the tracker private and prevent third-party websites from operating its forms.

* Loopback (this PC): allowed.
* Private-network devices (phone on the home Wi-Fi): only with server.lan_access on and the access key,
  given once as ?key=… and then kept in an HttpOnly cookie. The Hermes control API stays loopback-only.
* Everything else: refused.
"""
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from app.web import lan

LOOPBACK = {'localhost', '127.0.0.1', '::1'}

ASK_FOR_LINK = """<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Applier · Hermes</title><body style="font-family:system-ui;margin:2em;color:#123f45">
<h2>Applier · Hermes</h2><p>Open the access link from Telegram (or run <code>jt lan-link</code> on the PC).</p>"""


def _peer_is_loopback(request: Request) -> bool:
    host = request.client.host if request.client else ''
    # In-process test clients have no IP peer; real sockets always do.
    return host in LOOPBACK or host.startswith('127.') or host == 'testclient'


async def local_only(request: Request, call_next):
    if request.url.hostname in LOOPBACK and _peer_is_loopback(request):
        pass
    elif lan.enabled() and lan.private_peer(request.client.host if request.client else None):
        if request.url.path.startswith('/api/'):
            return PlainTextResponse('The control API is available on this PC only.', status_code=403)
        key = request.query_params.get('key')
        if key is not None:
            if not lan.key_ok(key):
                return HTMLResponse(ASK_FOR_LINK, status_code=401)
            rest = [(k, v) for k, v in request.query_params.multi_items() if k != 'key']
            target = request.url.path + (('?' + urlencode(rest)) if rest else '')
            resp = RedirectResponse(target, status_code=303)
            resp.set_cookie(lan.COOKIE, key, max_age=365 * 86400, httponly=True, samesite='lax', path='/')
            return resp
        if not lan.key_ok(request.cookies.get(lan.COOKIE)):
            return HTMLResponse(ASK_FOR_LINK, status_code=401)
    else:
        return PlainTextResponse('Local tracker only.', status_code=403)
    if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
        origin = request.headers.get('origin')
        expected = f'{request.url.scheme}://{request.headers.get("host", "")}'
        if ((origin is not None and origin != expected)
                or request.headers.get('sec-fetch-site') in {'cross-site', 'same-site'}):
            return PlainTextResponse('Cross-origin action denied.', status_code=403)
    return await call_next(request)
