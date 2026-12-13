"""Decide what to type into each form field, from the profile, the answers bank and learned answers."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

import yaml

from app import config
from app import profile as prof
from app.llm.backend import run_json

LEARNED_PATH = config.DATA_DIR / "answers_learned.yaml"

SCHEMA = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "value": {
                        "description": "text to type; the exact option label for select/radio/combobox/buttons; "
                                       "a list of option labels for multi-select checkbox groups; "
                                       "'yes'/'no' for a single checkbox; 'resume' or 'cover_letter' for file fields",
                        "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                    },
                    "source": {"type": "string", "enum": ["profile", "answers", "learned", "written", "diversity", "consent", "inferred"]},
                    "confident": {"type": "boolean", "description": "false when you guessed or the profile is unclear"},
                },
                "required": ["id", "value", "source", "confident"],
                "additionalProperties": False,
            },
        },
        "unanswered": {
            "type": "array",
            "description": "fields you must not or cannot fill; the user answers them",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["id", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["answers", "unanswered"],
    "additionalProperties": False,
}

PROMPT = """You fill in a job application form for the candidate. Decide the value for each FIELD.

RULES
1. Use only facts from CANDIDATE, ANSWERS BANK and LEARNED ANSWERS. Never invent facts (no fake
   numbers, employers, degrees, addresses, dates). If a REQUIRED fact is missing, put the field in
   `unanswered` with a short reason. Skip optional fields you have no fact for (leave them out).
2. Choice fields (select, radio, combobox, buttons): `value` must be one of the listed option labels,
   copied exactly. Checkbox group: a list of the labels that apply. Single checkbox: "yes" or "no".
3. Yes/No questions about skills or experience: answer from the profile honestly. Only "yes" when the
   profile clearly supports it; otherwise "no". Years of experience: count from the profile dates.
4. Free-text questions ("Why us?", "Tell us about a project", motivation): write 2-5 plain sentences
   from profile facts and the job posting, in the language of the question, in the voice of
   COVER LETTER STYLE. Mark source "written". Never claim things the profile does not show.
5. Files: the resume/CV field gets "resume"; a cover letter / motivation letter field gets
   "cover_letter". Leave out "Autofill from resume" / "parse my resume" uploads (they overwrite the
   form) and other uploads (portfolio, screenshots, certificates, transcripts).
6. Diversity / EEO / demographic questions (gender, ethnicity, race, sexual orientation, disability,
   veteran, age, transgender, communities): {diversity_rule}
7. Consent checkboxes (privacy policy, data processing, terms, "I confirm the information is correct"):
   {consent_rule} Marketing / talent pool / newsletter opt-ins: "no", unless required.
8. Salary questions: use the answers bank. A number field gets a number only (e.g. 90000).
   Notice period / start date / work permit / relocation: use the answers bank.
9. "How did you hear about us?": use answers.how_did_you_hear if set, else the job source "{source}".
10. Name fields: split the name (first / last) as needed. Phone: as in the profile. Location / city:
   the profile location. Country: Germany (unless the profile says otherwise).
11. Do not change fields that already have the right value (`value` shown in the field). You may
   leave them out.
12. Never fill password fields.

JOB
Company: {company}
Title: {title}
Location: {location}
Description (shortened):
{description}

COVER LETTER STYLE: {style}
COVER LETTER (already written for this job; reuse its sentences for motivation questions):
{cover_letter}

CANDIDATE (profile YAML)
{profile_yaml}

ANSWERS BANK
{answers_yaml}

LEARNED ANSWERS (earlier answers the candidate approved; question → answer)
{learned_yaml}

FIELDS (JSON; id, kind, label, required, options, current value)
{fields_json}
"""


def load_learned() -> dict[str, Any]:
    try:
        data = yaml.safe_load(LEARNED_PATH.read_text(encoding="utf-8")) if LEARNED_PATH.exists() else None
    except yaml.YAMLError:
        data = None
    return data or {}


def save_learned(pairs: dict[str, Any]) -> None:
    """Remember question → answer pairs from a submitted application (the user approved them)."""
    data = load_learned()
    for q, a in pairs.items():
        q = _norm_q(q)
        if q and a not in (None, "", []):
            data[q] = a
    LEARNED_PATH.parent.mkdir(parents=True, exist_ok=True)
    header = "# Answers the bot learned from submitted applications. Edit or delete freely.\n"
    LEARNED_PATH.write_text(header + yaml.safe_dump(data, allow_unicode=True, sort_keys=True, width=110), encoding="utf-8")


def _norm_q(q: str) -> str:
    q = re.sub(r"\s+", " ", (q or "")).strip().rstrip("*").strip()
    return q[:200]


def _slim_field(f: dict[str, Any]) -> dict[str, Any]:
    out = {k: f[k] for k in ("id", "kind", "label", "required") if k in f}
    for k in ("placeholder", "help", "name", "autocomplete", "accept"):
        if f.get(k):
            out[k] = f[k]
    if f.get("value"):
        out["value"] = f["value"]
    if f.get("options"):
        out["options"] = [o["label"] for o in f["options"]][:80]
    return out


def _cover_text(cover_doc: Any) -> str:
    if not cover_doc:
        return "(none)"
    cl = (cover_doc.content or {}).get("cover_letter") or {}
    return "\n\n".join([cl.get("greeting", "")] + list(cl.get("paragraphs") or []) + [cl.get("closing", "")]).strip()


def decide(fields: list[dict[str, Any]], job: Any, company: str, cover_doc: Any = None,
           p: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Return {answers: [...], unanswered: [...]} for the given fields (passwords are never sent)."""
    p = p if p is not None else prof.load()
    cfg = config.settings()["apply"]
    todo = [f for f in fields if f["kind"] != "password"]
    if not todo:
        return {"answers": [], "unanswered": []}
    slim_profile = {k: v for k, v in p.items() if k not in ("answers", "cover_letter", "skill_levels")}
    diversity = (p.get("personal") or {}).get("diversity")
    if cfg.get("diversity_questions") == "answer" and diversity:
        diversity_rule = f"answer from personal.diversity: {json.dumps(diversity, ensure_ascii=False)}; if not covered, choose the 'prefer not to answer' / 'decline' option."
    else:
        diversity_rule = ("choose the option that declines (\"I prefer not to answer\", \"Decline to self-identify\", "
                          "\"Keine Angabe\"). If no such option exists and the field is optional, leave it out; "
                          "if it is required, put it in unanswered.")
    consent_rule = ('tick them ("yes").' if cfg.get("auto_accept_terms", False)
                    else "put them in unanswered (the candidate ticks them).")
    prompt = PROMPT.format(
        diversity_rule=diversity_rule,
        consent_rule=consent_rule,
        source=getattr(job, "source", "") or "job board",
        company=company,
        title=job.title,
        location=job.location or "",
        description=(job.description_md or "")[:5000],
        style=(p.get("cover_letter") or {}).get("style", "plain and direct"),
        cover_letter=_cover_text(cover_doc),
        profile_yaml=yaml.safe_dump(slim_profile, sort_keys=False, allow_unicode=True),
        answers_yaml=yaml.safe_dump(p.get("answers") or {}, sort_keys=False, allow_unicode=True),
        learned_yaml=yaml.safe_dump(load_learned(), sort_keys=True, allow_unicode=True) or "(none)",
        fields_json=json.dumps([_slim_field(f) for f in todo], ensure_ascii=False, indent=0),
    )
    res = run_json(prompt, SCHEMA, smart=True)
    known = {f["id"] for f in todo}
    res["answers"] = [a for a in res.get("answers") or [] if a["id"] in known]
    res["unanswered"] = [u for u in res.get("unanswered") or [] if u["id"] in known]
    return res


def doc_files(resume_doc: Any, cover_doc: Any) -> dict[str, str]:
    out = {}
    if resume_doc and resume_doc.pdf_path and Path(resume_doc.pdf_path).exists():
        out["resume"] = resume_doc.pdf_path
    if cover_doc and cover_doc.pdf_path and Path(cover_doc.pdf_path).exists():
        out["cover_letter"] = cover_doc.pdf_path
    return out
