"""Email applications: a ready email with the tailored PDFs, as a Gmail DRAFT (never sent by the app).

Without Gmail access the app writes an .eml file that any mail program opens.
"""
from __future__ import annotations

import base64
import re
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from app import config, db
from app import profile as prof
from app.models import ApplyRun, Company, Document, Job


def _is_german(text: str) -> bool:
    words = re.findall(r"\b(und|wir|sie|ihre|für|mit|der|die|das|bewerbung)\b", (text or "").lower())
    return len(words) > 12


def build(run_id: int, to: str) -> tuple[EmailMessage, Path]:
    p = prof.load()
    personal = p.get("personal") or {}
    with db.session() as s:
        run = s.get(ApplyRun, run_id)
        job = s.get(Job, run.job_id)
        company = s.get(Company, job.company_id).name if job.company_id else ""
        resume = s.get(Document, run.resume_doc_id) if run.resume_doc_id else None
        cover = s.get(Document, run.cover_doc_id) if run.cover_doc_id else None
    german = _is_german(job.description_md or "")
    cl = (cover.content or {}).get("cover_letter") if cover else {}
    if cl and cl.get("paragraphs"):
        body = "\n\n".join([cl.get("greeting", "")] + list(cl["paragraphs"]) + [cl.get("closing", ""), personal.get("name", "")])
    else:
        body = ("Sehr geehrte Damen und Herren,\n\nanbei sende ich Ihnen meine Bewerbung als " if german
                else "Dear hiring team,\n\nplease find attached my application for the position ") + f"{job.title}.\n\n"
    contact = "\n".join(x for x in [personal.get("phone"), personal.get("email")] if x)
    body = body.strip() + ("\n\n" + contact if contact else "")
    msg = EmailMessage()
    msg["To"] = to
    if personal.get("email"):
        msg["From"] = f'{personal.get("name", "")} <{personal["email"]}>'
    msg["Subject"] = (f"Bewerbung als {job.title}" if german else f"Application: {job.title}") + (f" – {personal.get('name')}" if personal.get("name") else "")
    msg.set_content(body)
    for doc in (resume, cover):
        if doc and doc.pdf_path and Path(doc.pdf_path).exists():
            path = Path(doc.pdf_path)
            msg.add_attachment(path.read_bytes(), maintype="application", subtype="pdf", filename=path.name)
    out = config.DOCS_DIR / str(job.id) / f"application-email-run{run_id}.eml"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(bytes(msg))
    return msg, out


def prepare(run_id: int, to: str) -> str:
    msg, eml = build(run_id, to)
    try:
        from app.gmail import auth

        if not auth.is_authorized():
            raise PermissionError("Gmail is not connected")
        raw = base64.urlsafe_b64encode(bytes(msg)).decode()
        auth.service().users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
        return (f"The job asks for applications by email ({to}). A draft with your resume and cover letter is in "
                "Gmail → Drafts. Check it and send it, then press 'I sent it'.")
    except Exception as e:  # noqa: BLE001
        reason = "Gmail is not connected" if "not connected" in str(e) else f"Gmail draft failed ({str(e)[:120]})"
        return (f"The job asks for applications by email ({to}). {reason}, so I saved the email as a file: "
                f"open it with 'Open email file', check it and send it, then press 'I sent it'.")


def eml_path(run: Any) -> Path:
    with db.session() as s:
        job = s.get(Job, run.job_id)
    return config.DOCS_DIR / str(job.id) / f"application-email-run{run.id}.eml"
