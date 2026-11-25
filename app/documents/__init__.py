"""Resume PDF and DOCX, made on this PC with the web app's template and layout."""

from __future__ import annotations

from typing import Any, Literal

from app.documents.cover_letter_pdf import has_cover_letter, render_cover_letter_pdf
from app.documents.filename import build_resume_filename
from app.documents.resume_docx import render_resume_docx
from app.documents.resume_pdf import render_resume_pdf
from app.documents.template import DEFAULT_TEMPLATE, TemplateConfig, parse_template_config

#: "letter" is the cover letter, as a PDF.
Format = Literal["pdf", "docx", "letter"]

#: Bumped when the renderer's output changes, so cached files are made again.
RENDERER_VERSION = "1"

#: The cached file's name for each format.
CACHE_NAMES: dict[str, str] = {"pdf": "resume.pdf", "docx": "resume.docx", "letter": "cover_letter.pdf"}

__all__ = [
    "DEFAULT_TEMPLATE",
    "RENDERER_VERSION",
    "Format",
    "TemplateConfig",
    "CACHE_NAMES",
    "build_resume_filename",
    "has_cover_letter",
    "parse_template_config",
    "render_document",
]


def render_document(
    resume: dict[str, Any], config: TemplateConfig, company: str | None, role: str | None, fmt: Format
) -> tuple[bytes, str]:
    """The file and its name (`Full Name_Role_Company.pdf`), exactly as the web app names it."""
    role = (role or "").strip() or None
    contact = resume.get("contact") or {}
    name_role = role or (str(contact.get("headline") or "") or None)
    suffix = ".docx" if fmt == "docx" else ".pdf"
    filename = build_resume_filename(contact.get("fullName"), (company or "").strip() or None, name_role, suffix)
    if fmt == "letter":
        stem = filename[: -len(suffix)]
        return render_cover_letter_pdf(resume, config, role, company), f"{stem}_Cover_Letter.pdf"
    content = render_resume_docx(resume, config, role) if fmt == "docx" else render_resume_pdf(resume, config, role)
    return content, filename
