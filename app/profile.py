"""Helpers for the master profile (facts bank)."""
from __future__ import annotations

from typing import Any

from app import config


def load() -> dict[str, Any]:
    return config.profile()


def is_sample() -> bool:
    return not config.PROFILE_PATH.exists()


def fact_index(p: dict[str, Any] | None = None) -> dict[str, str]:
    """Map every fact id to its text. Section ids map to a short description of the section."""
    p = p if p is not None else load()
    idx: dict[str, str] = {}
    personal = p.get("personal") or {}
    if personal:
        idx["personal"] = ", ".join(
            f"{k}: {personal[k]}" for k in ("name", "headline", "location") if personal.get(k)
        )
    langs = p.get("spoken_languages") or []
    if langs:
        idx["spoken_languages"] = "; ".join(
            f"{l.get('language')} ({l.get('level')})" if isinstance(l, dict) else str(l) for l in langs
        )
    if p.get("summary"):
        idx["summary"] = str(p["summary"])
    if (p.get("cover_letter") or {}).get("base_text"):
        idx["cover_base"] = str(p["cover_letter"]["base_text"])
    for section in ("experience", "projects"):
        for item in p.get(section) or []:
            head = item.get("company") or item.get("name") or ""
            where = f" in {item['location']}" if item.get("location") else ""
            when = f" ({item.get('start')} to {item.get('end')})" if item.get("start") else ""
            idx[item["id"]] = f"{item.get('title', '')} at {head}{where}{when}".strip()
            for b in item.get("bullets") or []:
                idx[b["id"]] = b["text"]
    for ed in p.get("education") or []:
        idx[ed["id"]] = f"{ed.get('degree')} at {ed.get('school')}. {ed.get('details') or ''}".strip()
    for i, cert in enumerate(p.get("certifications") or []):
        cid = cert.get("id", f"cert_{i}") if isinstance(cert, dict) else f"cert_{i}"
        idx[cid] = cert.get("name", str(cert)) if isinstance(cert, dict) else str(cert)
    return idx


def all_skills(p: dict[str, Any] | None = None) -> dict[str, list[str]]:
    p = p if p is not None else load()
    skills = p.get("skills") or {}
    if isinstance(skills, list):
        return {"Skills": [str(s) for s in skills]}
    return {str(k): [str(x) for x in v or []] for k, v in skills.items()}


def personal_snapshot(p: dict[str, Any] | None = None) -> dict[str, Any]:
    """Values copied into an application record."""
    p = p if p is not None else load()
    return dict(p.get("personal") or {})


def answers(p: dict[str, Any] | None = None) -> dict[str, Any]:
    p = p if p is not None else load()
    return dict(p.get("answers") or {})
