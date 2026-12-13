"""Render tailored content into LaTeX and compile it to PDF with tectonic (or latexmk)."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

import jinja2

from app import config

_LATEX_SPECIAL = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}
_LATEX_RE = re.compile("|".join(re.escape(k) for k in _LATEX_SPECIAL))


def latex_escape(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    text = _LATEX_RE.sub(lambda m: _LATEX_SPECIAL[m.group()], text)
    # Typographic quotes and dashes are fine in UTF-8 with T1 fontenc.
    return text


def url_escape(value: Any) -> str:
    """For \\href targets: only % and # need escaping."""
    return str(value or "").replace("%", r"\%").replace("#", r"\#")


class _Escaped(str):
    """Marks a string that is already LaTeX (filters return it, finalize leaves it alone)."""


_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


def _finalize(value: Any) -> str:
    """Escape every value; then turn **key terms** (Markdown bold) into \\textbf{...}."""
    if isinstance(value, _Escaped):
        return value
    return _BOLD_RE.sub(r"\\textbf{\1}", latex_escape(value))


def _env() -> jinja2.Environment:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(config.TEMPLATES_DIR)),
        block_start_string="((*",
        block_end_string="*))",
        variable_start_string="(((",
        variable_end_string=")))",
        comment_start_string="((=",
        comment_end_string="=))",
        trim_blocks=True,
        lstrip_blocks=True,
        autoescape=False,
        finalize=_finalize,
        undefined=jinja2.ChainableUndefined,
    )
    env.filters["url"] = lambda v: _Escaped(url_escape(v))
    env.filters["join"] = lambda seq, sep=", ": sep.join(str(x) for x in seq or [])
    env.filters["raw"] = lambda v: _Escaped(str(v))
    return env


def template_name(kind: str) -> str:
    local = config.TEMPLATES_DIR / f"{kind}.local.tex.j2"
    return local.name if local.exists() else f"{kind}.tex.j2"


def render_tex(kind: str, context: dict[str, Any]) -> str:
    return _env().get_template(template_name(kind)).render(**context)


def latex_engine() -> Optional[list[str]]:
    if shutil.which("tectonic"):
        return ["tectonic", "--keep-logs", "--chatter", "minimal"]
    if shutil.which("latexmk"):
        return ["latexmk", "-pdf", "-interaction=nonstopmode", "-halt-on-error"]
    if shutil.which("pdflatex"):
        return ["pdflatex", "-interaction=nonstopmode", "-halt-on-error"]
    return None


def compile_pdf(tex_path: Path, timeout: int = 180) -> Path:
    """Compile tex_path and return the PDF path. Raise RuntimeError with the log tail on failure."""
    engine = latex_engine()
    if engine is None:
        raise RuntimeError(
            "No LaTeX engine found. Install one with:  sudo pacman -S tectonic"
        )
    proc = subprocess.run(
        [*engine, tex_path.name],
        cwd=tex_path.parent,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    pdf = tex_path.with_suffix(".pdf")
    if proc.returncode != 0 or not pdf.exists():
        tail = (proc.stdout + "\n" + proc.stderr).strip().splitlines()[-25:]
        raise RuntimeError("LaTeX failed:\n" + "\n".join(tail))
    return pdf
