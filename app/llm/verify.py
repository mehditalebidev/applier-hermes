"""Check tailored content against the facts bank.

Two layers:
1. Rule checks (no LLM): every id exists, every skill is in the profile.
2. LLM check: each rewritten line must not claim more than its source fact.
"""
from __future__ import annotations

from typing import Any

from app import profile as prof
from app.llm.backend import run_json


def rule_check(content: dict[str, Any], p: dict[str, Any]) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    idx = prof.fact_index(p)
    exp_ids = {e["id"] for e in p.get("experience") or []}
    proj_ids = {e["id"] for e in p.get("projects") or []}
    for section, valid in (("experience", exp_ids), ("projects", proj_ids)):
        for entry in content.get(section) or []:
            if entry.get("id") not in valid:
                issues.append({"where": f"{section}:{entry.get('id')}", "issue": "unknown entry id (not in profile)"})
            for b in entry.get("bullets") or []:
                if b.get("source_id") not in idx:
                    issues.append({"where": b.get("text", "")[:80], "issue": f"source_id {b.get('source_id')!r} is not in the profile"})
    known = {s.lower() for items in prof.all_skills(p).values() for s in items}
    for group in content.get("skills") or []:
        for s in group.get("items") or []:
            if s.lower() not in known:
                issues.append({"where": f"skill: {s}", "issue": "skill is not in the profile"})
    included = {e.get("id") for e in content.get("experience") or []}
    for missing in exp_ids - included:
        issues.append({"where": f"experience:{missing}", "issue": "experience entry left out (gap in CV)"})
    return issues


_SCHEMA = {
    "type": "object",
    "properties": {
        "problems": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "line": {"type": "integer"},
                    "issue": {"type": "string"},
                    "severity": {"type": "string", "enum": ["high", "low"]},
                },
                "required": ["line", "issue", "severity"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["problems"],
    "additionalProperties": False,
}

_PROMPT = """You are a strict fact checker for a resume and cover letter.
For each numbered LINE, compare it with its SOURCE facts. Report a problem when the line claims
anything the sources do not support: a new tool or technology, a bigger number, a stronger role
("led" vs "helped"), a new result, a different employer, or a skill the candidate does not have.
Rewording, shortening and using synonyms with the same meaning are fine. Do not report style issues.
Statements about the employer, the role or why the candidate is interested are NOT claims about
the candidate: do not report them. Simple arithmetic from profile dates is fine.
Use severity "high" only for a false or invented claim about the candidate.
Report only real problems. An empty list is a good answer.

{lines}

ALL PROFILE FACTS (for cover letter lines, any of these may be the source):
{all_facts}
"""


def llm_check(content: dict[str, Any], p: dict[str, Any]) -> list[dict[str, str]]:
    idx = prof.fact_index(p)
    lines: list[tuple[str, str]] = []
    for section in ("experience", "projects"):
        for entry in content.get(section) or []:
            for b in entry.get("bullets") or []:
                lines.append((b.get("text", ""), idx.get(b.get("source_id"), "(missing source)")))
    if content.get("summary"):
        lines.append((content["summary"], "(any profile fact)"))
    cover = content.get("cover_letter") or {}
    for para in cover.get("paragraphs") or []:
        lines.append((para, "(any profile fact)"))
    if not lines:
        return []
    numbered = "\n".join(f"LINE {i}: {t}\nSOURCE {i}: {s}\n" for i, (t, s) in enumerate(lines, 1))
    all_facts = "\n".join(f"- [{k}] {v}" for k, v in idx.items())
    all_facts += "\n- [skills] " + "; ".join(
        f"{cat}: {', '.join(items)}" for cat, items in prof.all_skills(p).items()
    )
    res = run_json(_PROMPT.format(lines=numbered, all_facts=all_facts), _SCHEMA)
    out = []
    for prob in res.get("problems") or []:
        n = prob.get("line", 0)
        text = lines[n - 1][0] if 1 <= n <= len(lines) else "?"
        out.append({"where": text[:120], "issue": prob.get("issue", ""), "severity": prob.get("severity", "high")})
    return out


def verify(content: dict[str, Any], p: dict[str, Any] | None = None, use_llm: bool = True) -> list[dict[str, str]]:
    p = p if p is not None else prof.load()
    issues = rule_check(content, p)
    if use_llm:
        issues += llm_check(content, p)
    return issues
