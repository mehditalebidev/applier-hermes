"""Optional access from other devices on the home network (server.lan_access in config/settings.yaml).

Loopback needs nothing. A device on a private network (phone on the same Wi-Fi) must open the key link
once; the key is then kept in an HttpOnly cookie. The Hermes control API stays loopback-only.
"""
from __future__ import annotations

import hmac
import os
import secrets
import socket
from ipaddress import ip_address
from urllib.parse import urlencode

from app import config

COOKIE = 'applier_hermes_key'


def enabled() -> bool:
    return bool(config.settings()['server'].get('lan_access'))


def _key_path():
    return config.DATA_DIR / 'lan-access.key'


def access_key(rotate: bool = False) -> str:
    path = _key_path()
    if not rotate:
        try:
            key = path.read_text().strip()
            if len(key) >= 30:
                return key
        except OSError:
            pass
    key = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(key + '\n')
    os.replace(tmp, path)
    return key


def key_ok(candidate: str | None) -> bool:
    return bool(candidate) and hmac.compare_digest(candidate.encode(), access_key().encode())


def private_peer(host: str | None) -> bool:
    try:
        ip = ip_address(host or '')
    except ValueError:
        return False
    return ip.is_private and not ip.is_loopback and not ip.is_link_local


def lan_ips() -> list[str]:
    """This machine's address on the default route (the Wi-Fi), without sending anything."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('192.0.2.1', 9))  # UDP connect only selects the outgoing interface
        ip = s.getsockname()[0]
    except OSError:
        return []
    finally:
        s.close()
    return [ip] if private_peer(ip) else []


def links() -> list[str]:
    port = int(config.settings()['server']['port'])
    q = urlencode({'key': access_key()})
    # IP links only: this host's mDNS name can resolve to a Docker bridge address.
    return [f'http://{ip}:{port}/?{q}' for ip in lan_ips()]
