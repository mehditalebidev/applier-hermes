"""Detect authentication boundaries without reading credentials or interacting with the form."""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit
import re

from app import db


AUTH_JS = r"""() => {
  const visible = e => !!(e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
  const auth = /^(sign[ -]?(in|up)|log[ -]?in|register|create (an? )?account|anmelden|einloggen|registrieren|konto erstellen|(?:sign in|continue|log in) with .+|mit .+ anmelden)(?: to continue)?[.!]?$/i;
  const scan = root => {
    if ([...root.querySelectorAll('input[type=password],input[autocomplete~=one-time-code],input[autocomplete~=current-password],input[autocomplete~=new-password]')].some(visible)) return true;
    if ([...root.querySelectorAll('button,a,input[type=submit],[role=button],h1,h2,legend')].some(e => visible(e) && auth.test((e.innerText || e.getAttribute('aria-label') || e.getAttribute('value') || '').trim()))) return true;
    return [...root.querySelectorAll('*')].some(e => e.shadowRoot && scan(e.shadowRoot));
  }; return scan(document);
}"""


def needs_auth(page: Any) -> bool:
    for frame in page.frames:
        if re.search(r'/(?:sign[-_]?in|sign[-_]?up|log[-_]?in|register|registration|create[-_]?account|oauth|sso)(?:[/;.]|$)', urlsplit(frame.url).path, re.I):
            return True
        if frame.evaluate(AUTH_JS):
            return True
    return False


def list_accounts() -> list[dict[str, Any]]:
    """Historical portal metadata for the UI; no access to a credential store."""
    try:
        return json.loads(db.kv_get('apply_accounts', '[]') or '[]')
    except ValueError:
        return []
