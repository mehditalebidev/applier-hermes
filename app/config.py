"""Paths and YAML config loading."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(os.environ.get("JT_ROOT", Path(__file__).resolve().parent.parent))
CONFIG_DIR = ROOT / "config"
DATA_DIR = Path(os.environ.get("JT_DATA", ROOT / "data"))
DOCS_DIR = DATA_DIR / "docs"
DB_PATH = DATA_DIR / "tracker.db"
TEMPLATES_DIR = CONFIG_DIR / "templates"

PROFILE_PATH = Path(os.environ.get("JT_PROFILE", CONFIG_DIR / "profile.yaml"))
PROFILE_SAMPLE_PATH = CONFIG_DIR / "profile.sample.yaml"
COMPANIES_PATH = CONFIG_DIR / "companies.yaml"
SETTINGS_PATH = CONFIG_DIR / "settings.yaml"

DEFAULT_SETTINGS: dict[str, Any] = {
    "search": {
        "keywords": [],          # title must contain one of these (case-insensitive); empty = all
        "exclude_keywords": [],  # title must not contain any of these
        "locations": [],         # location must contain one of these; empty = all
        "allow_remote": True,
    },
    "scoring": {"auto_score": True, "shortlist_threshold": 4},
    "tracking": {"ghosted_after_days": 30},
    "llm": {
        "backend": "hermes",       # hermes (installed Hermes providers/logins) | openai (any Chat Completions URL)
        "provider": "",            # hermes: provider name, e.g. xai-oauth, anthropic, openrouter; empty = main model
        "base_url": "",            # openai: API root, e.g. http://localhost:11434/v1
        "fast_model": "",          # scoring, checks, classification; empty = backend default
        "smart_model": "",         # tailoring, form answers, imports; empty = fast_model
        "reasoning_effort": "",    # low | medium | high | xhigh | max; empty = provider default
        "hermes_python": "",       # empty = found from $HERMES_HOME/installs
        "timeout_seconds": 240,
    },
    "gmail": {"initial_days": 60, "poll_minutes": 10},
    "discovery": {"poll_hours": 6},
    "server": {
        "host": "127.0.0.1",
        "port": 8766,
        "lan_access": False,   # True: also listen on the home network; phones need the key link (jt lan-link)
    },
    "apply": {
        "headless": False,            # show the bot's browser window
        "auto_submit": [],            # sites that may submit without review, e.g. [greenhouse, lever, ashby]
        "auto_accept_terms": False,   # leave consent for the applicant by default
        "create_accounts": False,     # authentication is always handled by the applicant
        "auto_approve_verified_documents": False,  # True: clean, fact-checked PDFs count as approved
        "diversity_questions": "decline",   # decline | answer (answer uses personal.diversity in the profile)
        "notify": True,               # desktop notification when the bot needs you
        "max_steps": 12,
    },
}


def _deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_yaml(path: Path) -> Any:
    if not path.exists():
        return None
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def settings() -> dict[str, Any]:
    return _deep_merge(DEFAULT_SETTINGS, load_yaml(SETTINGS_PATH) or {})


def profile_path() -> Path:
    return PROFILE_PATH if PROFILE_PATH.exists() else PROFILE_SAMPLE_PATH


def profile() -> dict[str, Any]:
    return load_yaml(profile_path()) or {}


def companies() -> list[dict[str, Any]]:
    return (load_yaml(COMPANIES_PATH) or {}).get("companies", []) or []


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)


@lru_cache
def templates_dir() -> Path:
    return TEMPLATES_DIR
