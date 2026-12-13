"""Score how well a job matches the profile (1..5)."""
from __future__ import annotations

from typing import Any

import yaml

from app import profile as prof
from app.llm.backend import run_json

SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "number", "minimum": 1, "maximum": 5},
        "summary": {"type": "string", "description": "one sentence: fit and the main reason"},
        "reasons": {"type": "array", "items": {"type": "string"}, "description": "matching points"},
        "gaps": {"type": "array", "items": {"type": "string"}, "description": "requirements the profile lacks"},
        "seniority_fit": {"type": "string", "enum": ["under", "match", "over", "unknown"]},
        "language_requirements": {"type": "string"},
    },
    "required": ["score", "summary", "reasons", "gaps", "seniority_fit", "language_requirements"],
    "additionalProperties": False,
}

PROMPT = """Rate how well this candidate fits the job. The question is: should the candidate apply?

Scale (half points allowed):
5 = excellent: core stack and seniority match, almost all must-haves are met.
4 = good: core stack matches; the gaps are learnable tools or nice-to-haves. Worth applying.
3 = possible: related stack or 1-2 real must-have gaps (e.g. a missing framework, one year short).
2 = weak: different main language/stack, or a clear hard blocker that IS stated in the profile.
1 = no fit: different field or level.

Rules:
- Judge the core: main programming languages, backend/cloud experience, seniority.
  A missing specific library, tool or domain is a small gap, not a blocker.
- "5 years" versus "6+ years" is a small gap (about half a point at most).
- If the profile does not say something (spoken languages, work permit, a framework that is
  normal for the candidate's stack such as ASP.NET Core or Entity Framework for a .NET developer),
  treat it as UNKNOWN: list it in gaps as "unknown: …", but lower the score by at most half a point
  in total for all unknowns together.
- A role that is clearly a lead/manager role, or needs a different main language
  (Go, C++, Ruby, Kotlin …) as the main skill, is at most 3.
- skill_levels shows the real depth: "exposure_only" items are NOT production experience.
  skills_not_have lists confirmed gaps.
- Applied AI / LLM roles: the candidate has professional AI-agent and LLM-integration work and
  personal MCP/RAG projects, but no ML training or fine-tuning. A Python-first AI role is at most 3.5;
  an ML research / model training role is at most 2.
- German: compare the job's German requirement with the profile level (spoken_languages).
  Fluent / business / C1 German as a must-have, or a German-only posting for a customer-facing
  role, is a hard blocker: at most 2.5. "German is a plus" is a small gap.
- Location: the candidate lives in the profile location. A hybrid/on-site role there is fine.

Candidate preferences and constraints:
{prefs}

JOB
Company: {company}
Title: {title}
Location: {location} {remote}
Description:
{description}

CANDIDATE PROFILE (YAML)
{profile_yaml}
"""


def score_job(job: Any, company_name: str, p: dict[str, Any] | None = None) -> dict[str, Any]:
    p = p if p is not None else prof.load()
    slim = {k: v for k, v in p.items() if k in ("summary", "experience", "projects", "education", "skills", "skill_levels", "skills_not_have",
                                                  "learning_now", "previous_experience_unassigned", "spoken_languages", "certifications")}
    prefs = yaml.safe_dump({"location": (p.get("personal") or {}).get("location"), **(p.get("preferences") or {}), **{k: v for k, v in (p.get("answers") or {}).items() if k in ("work_authorization", "willing_to_relocate")}}, allow_unicode=True)
    prompt = PROMPT.format(
        prefs=prefs,
        company=company_name,
        title=job.title,
        location=job.location or "unknown",
        remote="(remote possible)" if job.remote else "",
        description=(job.description_md or "(no description)")[:12000],
        profile_yaml=yaml.safe_dump(slim, sort_keys=False, allow_unicode=True),
    )
    return run_json(prompt, SCHEMA)
