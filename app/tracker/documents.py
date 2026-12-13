"""Create, version and render resume / cover letter documents for a job."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Optional

from sqlmodel import Session, func, select

from app import config
from app import profile as prof
from app.models import Company, Document, Job
from app.render import latex


def _next_version(s: Session, job_id: int, kind: str) -> int:
    v = s.exec(
        select(func.max(Document.version)).where(Document.job_id == job_id, Document.kind == kind)
    ).one()
    return (v or 0) + 1


def photo_path(p: dict[str, Any]) -> Optional[str]:
    """personal.photo is a path relative to config/ (or absolute). Return it if the file exists."""
    raw = (p.get("personal") or {}).get("photo")
    if not raw:
        return None
    path = Path(raw) if Path(raw).is_absolute() else config.CONFIG_DIR / raw
    return str(path.resolve()) if path.exists() else None


def resume_context(content: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    """Merge tailored content with fixed profile facts (names, titles, dates come from the profile)."""
    exp_by_id = {e["id"]: e for e in p.get("experience") or []}
    proj_by_id = {e["id"]: e for e in p.get("projects") or []}
    experience = []
    for entry in content.get("experience") or []:
        base = exp_by_id.get(entry.get("id"))
        if not base:
            continue
        experience.append({**{k: v for k, v in base.items() if k != "bullets"}, "bullets": entry.get("bullets") or []})
    projects = []
    for entry in content.get("projects") or []:
        base = proj_by_id.get(entry.get("id"))
        if not base:
            continue
        projects.append({**{k: v for k, v in base.items() if k != "bullets"}, "bullets": entry.get("bullets") or []})
    return {
        "p": p.get("personal") or {},
        "headline": content.get("headline") or (p.get("personal") or {}).get("headline"),
        "summary": content.get("summary"),
        "experience": experience,
        "projects": projects,
        "skills": content.get("skills") or [{"category": k, "items": v} for k, v in prof.all_skills(p).items()],
        "education": p.get("education") or [],
        "spoken_languages": p.get("spoken_languages") or [],
        "photo_path": photo_path(p),
    }


def cover_context(content: dict[str, Any], p: dict[str, Any], job: Job, company: str) -> dict[str, Any]:
    cover = content.get("cover_letter") or content
    return {
        "p": p.get("personal") or {},
        "photo_path": photo_path(p),
        "date": date.today().strftime("%d %B %Y"),
        "company": company,
        "job_title": job.title,
        "job_location": job.location,
        "greeting": cover.get("greeting") or "Dear Hiring Team,",
        "paragraphs": cover.get("paragraphs") or [],
        "closing": cover.get("closing") or (p.get("cover_letter") or {}).get("sign_off", "Best regards"),
    }


def _file_stem(p: dict[str, Any], kind: str, company: str, version: int) -> str:
    name = ((p.get("personal") or {}).get("name") or "cv").replace(" ", "_")
    safe_company = "".join(c for c in company if c.isalnum() or c in "-_") or "company"
    label = "Resume" if kind == "resume" else "Cover_Letter"
    return f"{name}_{label}_{safe_company}_v{version}"


def _pages(pdf: Path) -> int:
    """Number of pages in a PDF (pdfinfo if present, else a raw count)."""
    import re
    import shutil
    import subprocess

    if shutil.which("pdfinfo"):
        out = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True).stdout
        m = re.search(r"^Pages:\s+(\d+)", out, re.M)
        if m:
            return int(m.group(1))
    return max(1, len(re.findall(rb"/Type\s*/Page[^s]", pdf.read_bytes())))


def _trim_resume(content: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Remove one low-priority item so the resume fits one page. None = nothing left to remove."""
    import copy

    c = copy.deepcopy(content)
    entries = [e for e in (c.get("projects") or []) if e.get("bullets")]
    if entries:  # projects go first: drop their last bullets, then the project
        e = entries[-1]
        e["bullets"].pop()
        if not e["bullets"]:
            c["projects"].remove(e)
        return c
    exp = c.get("experience") or []
    skills = c.get("skills") or []

    def pop_from(entries: list[dict[str, Any]], keep: int) -> bool:
        cands = [e for e in entries if len(e.get("bullets") or []) > keep]
        if not cands:
            return False
        max(cands, key=lambda e: len(e["bullets"]))["bullets"].pop()  # last bullet = least relevant
        return True

    # Older jobs shrink first, then the current job down to 4, then skills, then the current job to 2.
    if pop_from(exp[1:], 2) or pop_from(exp[:1], 4):
        return c
    if len(skills) > 3:
        skills.pop()
        return c
    if pop_from(exp[:1], 2):
        return c
    return None


def render(s: Session, doc: Document, job: Job, p: Optional[dict[str, Any]] = None) -> Document:
    """Write the .tex file and compile the PDF. Errors are stored on the document."""
    p = p if p is not None else prof.load()
    company = s.get(Company, job.company_id).name if job.company_id else "Company"
    ctx = (
        resume_context(doc.content, p)
        if doc.kind == "resume"
        else cover_context(doc.content, p, job, company)
    )
    out_dir: Path = config.DOCS_DIR / str(job.id)
    out_dir.mkdir(parents=True, exist_ok=True)
    tex_path = out_dir / f"{_file_stem(p, doc.kind, company, doc.version)}.tex"
    doc.tex_path = str(tex_path)
    try:
        content = doc.content
        for _ in range(8):
            tex_path.write_text(latex.render_tex(doc.kind, ctx), encoding="utf-8")
            pdf = latex.compile_pdf(tex_path)
            if doc.kind != "resume" or _pages(pdf) <= 1:
                break
            trimmed = _trim_resume(content)
            if trimmed is None:
                break
            content = trimmed
            ctx = resume_context(content, p)
        if content is not doc.content:
            doc.content = content  # store what is on the page, so the editor matches the PDF
        doc.pdf_path = str(pdf)
        doc.render_error = None
    except Exception as e:  # noqa: BLE001 - show any render failure in the UI
        doc.pdf_path = None
        doc.render_error = str(e)
    s.add(doc)
    return doc


def create_pair(
    s: Session, job: Job, tailored: dict[str, Any], issues: list[dict[str, str]], p: dict[str, Any]
) -> tuple[Document, Document]:
    """Store tailored output as a new resume version and a new cover letter version, then render both."""
    resume_content = {k: v for k, v in tailored.items() if k != "cover_letter"}
    cover_content = {"cover_letter": tailored.get("cover_letter") or {}}
    cover_texts = set((tailored.get("cover_letter") or {}).get("paragraphs") or [])
    resume_issues = [i for i in issues if i.get("where") not in {t[:120] for t in cover_texts}]
    cover_issues = [i for i in issues if i.get("where") in {t[:120] for t in cover_texts}]
    docs = []
    for kind, content, kind_issues in (
        ("resume", resume_content, resume_issues),
        ("cover_letter", cover_content, cover_issues),
    ):
        doc = Document(
            job_id=job.id,
            kind=kind,
            version=_next_version(s, job.id, kind),
            content=content,
            verified=not any(i.get("severity", "high") == "high" for i in kind_issues),
            verify_notes=kind_issues,
        )
        s.add(doc)
        s.flush()
        render(s, doc, job, p)
        docs.append(doc)
    return docs[0], docs[1]


def new_version_from_edit(s: Session, old: Document, job: Job, content: dict[str, Any]) -> Document:
    """The user edited the JSON in the UI: save as a new version and render it."""
    p = prof.load()
    from app.llm.verify import rule_check

    issues = rule_check(content, p) if old.kind == "resume" else []
    doc = Document(
        job_id=job.id,
        kind=old.kind,
        version=_next_version(s, job.id, old.kind),
        content=content,
        verified=None if not issues else False,
        verify_notes=issues + [{"where": "edit", "issue": "Edited by hand; LLM fact check not run.", "severity": "low"}],
    )
    s.add(doc)
    s.flush()
    render(s, doc, job, p)
    return doc
