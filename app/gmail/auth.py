"""Gmail OAuth (installed-app flow; read + draft scopes, no send). Token lives in data/ and never leaves this PC."""
from __future__ import annotations

from pathlib import Path

from app import config

# readonly: read replies and alerts. compose: create DRAFTS for email applications (the app never sends).
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.compose"]


def client_secret_path() -> Path:
    return config.DATA_DIR / "client_secret.json"


def token_path() -> Path:
    return config.DATA_DIR / "gmail_token.json"


def is_configured() -> bool:
    return client_secret_path().exists()


def is_authorized() -> bool:
    return token_path().exists()


def authorize() -> None:
    """Open the browser for Google consent and save the token. Run from the CLI: `jt gmail-auth`."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    if not is_configured():
        raise FileNotFoundError(
            f"Put the OAuth client file at {client_secret_path()} first (see README: Gmail setup)."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret_path()), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, prompt="consent")
    token_path().write_text(creds.to_json(), encoding="utf-8")
    token_path().chmod(0o600)


def credentials():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not is_authorized():
        raise PermissionError("Gmail is not connected. Run:  uv run jt gmail-auth")
    creds = Credentials.from_authorized_user_file(str(token_path()), SCOPES)
    if not creds.valid and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        token_path().write_text(creds.to_json(), encoding="utf-8")
    return creds


def service():
    from googleapiclient.discovery import build

    return build("gmail", "v1", credentials=credentials(), cache_discovery=False)
