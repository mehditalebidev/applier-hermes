"""Tailor the resume and cover letter to one job. The LLM only selects and rephrases facts."""
from __future__ import annotations

from typing import Any

import yaml

from app import profile as prof
from app.llm.backend import run_json

_BULLET = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "source_id": {"type": "string", "description": "id of the profile bullet this line is based on"},
    },
    "required": ["text", "source_id"],
    "additionalProperties": False,
}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "at most 4 words / 35 characters, e.g. 'Backend Engineer (C#/.NET)'"},
        "summary": {"type": "string"},
        "experience": {
            "type": "array",
            "description": "profile experience entries to include, most relevant bullets first",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "bullets": {"type": "array", "items": _BULLET},
                },
                "required": ["id", "bullets"],
                "additionalProperties": False,
            },
        },
        "projects": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "bullets": {"type": "array", "items": _BULLET}},
                "required": ["id", "bullets"],
                "additionalProperties": False,
            },
        },
        "skills": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                    "items": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["category", "items"],
                "additionalProperties": False,
            },
        },
        "cover_letter": {
            "type": "object",
            "properties": {
                "greeting": {"type": "string"},
                "paragraphs": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 5},
                "closing": {"type": "string"},
            },
            "required": ["greeting", "paragraphs", "closing"],
            "additionalProperties": False,
        },
        "keywords_covered": {"type": "array", "items": {"type": "string"}},
        "keywords_missing": {
            "type": "array",
            "items": {"type": "string"},
            "description": "important job requirements the profile has no fact for",
        },
    },
    "required": ["headline", "summary", "experience", "projects", "skills", "cover_letter",
                 "keywords_covered", "keywords_missing"],
    "additionalProperties": False,
}

PROMPT = """You tailor a candidate's resume and cover letter to one job posting.

HARD RULES
1. Use ONLY facts in the PROFILE below. Do not add any tool, number, employer, title, degree,
   duty or result that is not in the profile. If the job asks for something the profile does not
   have, list it in keywords_missing. Do not hint that the candidate has it.
2. Each resume bullet must set source_id to the id of the ONE profile bullet it rephrases.
   Rephrase to use the job's wording where the meaning stays exactly the same. Keep numbers exact.
   Mark 1-3 key terms per bullet (technologies, results) as **bold** with double asterisks, like
   the profile does; prefer terms the job asks for. Do not bold whole sentences.
3. Experience and project `id` values must be profile ids. Include every experience entry
   (recent work must not disappear), but choose and order the bullets by relevance (2-5 each).
   Include only relevant projects (0-3).
4. Skills: reorder and group profile skills so the most relevant come first. Use only skills that
   appear in the profile skills lists. Drop irrelevant ones.
5. The summary: 2-3 sentences, built only from profile facts, aimed at this role.
6. Cover letter: {language_rule} Keep the candidate's voice from cover_letter.base_text
   and follow cover_letter.style.
   3-4 short paragraphs: why this company/role (use the posting), 2 concrete matching facts,
   a short close. No clichés like "I am writing to express my interest". No fake enthusiasm about
   facts you do not know. Do not list the candidate's weaknesses or missing requirements in the
   letter; lead with real strengths that match. Greeting: use a name only if the posting gives a hiring contact.
   Closing: use profile cover_letter.sign_off if present.
7. Keep it to ONE resume page: 9-12 bullets in total (the current job up to 6, older jobs 2-3 each),
   at most 4 skill groups with at most 8 items each.
8. headline: at most 4 words and 35 characters, e.g. "Backend Engineer (C#/.NET)".

JOB
Company: {company}
Title: {title}
Location: {location}
Description:
{description}

PROFILE (YAML)
{profile_yaml}
"""


def tailor(job: Any, company_name: str, p: dict[str, Any] | None = None) -> dict[str, Any]:
    p = p if p is not None else prof.load()
    # Contact details and form answers are not needed for tailoring.
    profile_for_llm = {k: v for k, v in p.items() if k not in ("answers", "personal")}
    profile_for_llm["personal"] = {"headline": (p.get("personal") or {}).get("headline")}
    desc = (job.description_md or "(no description; use the title only)")[:14000]
    prompt = PROMPT.format(
        company=company_name,
        title=job.title,
        location=job.location or "",
        description=desc,
        profile_yaml=yaml.safe_dump(profile_for_llm, sort_keys=False, allow_unicode=True),
        language_rule="Write it in the same language as the job posting.",
    )
    return run_json(prompt, SCHEMA, smart=True)
