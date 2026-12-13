"""LLM classification of one job-related email."""
from __future__ import annotations

from typing import Any

from app.gmail.parse import ParsedEmail
from app.llm.backend import run_json

CATEGORIES = [
    "application_received",  # automatic or human confirmation that the application arrived
    "rejection",
    "assessment",            # coding challenge, test, take-home, questionnaire
    "interview_invite",      # invitation or scheduling of any interview / call
    "offer",
    "recruiter_outreach",    # a recruiter contacts the candidate about a role
    "status_update",         # other news about an existing application (delays, still reviewing)
    "job_alert",             # a list of recommended jobs (LinkedIn alerts etc.)
    "other",                 # not about the candidate's job search
]

SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": CATEGORIES},
        "company": {"type": "string", "description": "hiring company name (not the ATS vendor)"},
        "role_title": {"type": "string"},
        "matched_job_id": {"type": "integer", "description": "id from TRACKED JOBS, or 0 if none fits"},
        "summary": {"type": "string", "description": "one short sentence for a timeline"},
        "next_step": {"type": "string", "description": "what the candidate must do next, or empty"},
        "deadline_or_datetime": {"type": "string", "description": "ISO date/time of interview or deadline, or empty"},
        "contact_name": {"type": "string"},
        "contact_email": {"type": "string"},
        "contact_role": {"type": "string"},
        "alert_jobs": {
            "type": "array",
            "description": "only for job_alert: each listed job",
            "items": {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "title": {"type": "string"},
                    "location": {"type": "string"},
                    "url": {"type": "string"},
                },
                "required": ["company", "title", "location", "url"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["category", "company", "role_title", "matched_job_id", "summary", "next_step",
                 "deadline_or_datetime", "contact_name", "contact_email", "contact_role", "alert_jobs"],
    "additionalProperties": False,
}

PROMPT = """Classify this email from the candidate's inbox for their job application tracker.

Pick the most specific category. Emails from ATS systems (Greenhouse, Lever, Workday, Personio …)
are sent for the hiring company: name the hiring company, not the ATS.
A generic "we received your application" is application_received. "Unfortunately / we decided to
move forward with other candidates / leider" is rejection. A calendar link or interview scheduling
is interview_invite. Newsletters, marketing and unrelated mail are "other".

Set matched_job_id to the id of the TRACKED JOB this email is about (same company and the same or a
very similar role). Use 0 when no tracked job fits or you are not sure.
For contact_*: only a real human recruiter/hiring manager named in the email; else empty strings.
For alert_jobs: only for job_alert; copy each job's company, title, location and its link URL.
Use empty strings for unknown text fields.

TRACKED JOBS (id | company | title | status):
{jobs}

EMAIL
From: {from_name} <{from_addr}>
Date: {date}
Subject: {subject}

{body}
"""


def classify(e: ParsedEmail, tracked: list[tuple[int, str, str, str]]) -> dict[str, Any]:
    jobs = "\n".join(f"{i} | {c} | {t} | {s}" for i, c, t, s in tracked) or "(none)"
    prompt = PROMPT.format(
        jobs=jobs,
        from_name=e.from_name,
        from_addr=e.from_addr,
        date=e.date.isoformat(),
        subject=e.subject,
        body=e.body_text[:12000],
    )
    return run_json(prompt, SCHEMA)
