"""The cover letter PDF: the resume's header, then the letter.

Same template as the resume (fonts, colours, margins, header), so the two
files look like one set. The letter comes from the resume JSON's
`coverLetter` ({greeting, paragraphs, closing}).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.documents.pdf_writer import PdfInfo, write_pdf
from app.documents.resume_pdf import Block, ResumeLayout, _Builder
from app.documents.template import DEFAULT_TEMPLATE, TemplateConfig
from app.documents.text import Span


def has_cover_letter(resume: dict[str, Any]) -> bool:
    letter = resume.get("coverLetter")
    return isinstance(letter, dict) and any(str(p or "").strip() for p in letter.get("paragraphs") or [])


class CoverLetterLayout(ResumeLayout):
    def __init__(
        self, resume: dict[str, Any], config: TemplateConfig, role: str | None, company: str | None, today: date
    ) -> None:
        super().__init__(resume, config, role)
        self.company = (company or "").strip()
        self.today = today

    def _paragraph(self, text: str, gap_after: float) -> Block:
        b = _Builder()
        align = "justify" if self.c.justify_text else "left"
        height = b.text([Span(text, self.body)], 0, 0, self.width, align)
        return Block(height, b.calls, 0, gap_after)

    def blocks(self) -> list[Block]:
        letter = self.resume.get("coverLetter") or {}
        gap = self.body.line_height * 0.9
        result = [self.header()]
        dated = self.today.strftime("%B %d, %Y").replace(" 0", " ")
        result.append(self._paragraph(dated, gap))
        if self.company:
            result.append(self._paragraph(self.company, gap))
        greeting = str(letter.get("greeting") or "").strip() or "Dear Hiring Manager,"
        result.append(self._paragraph(greeting, gap))
        for paragraph in letter.get("paragraphs") or []:
            text = str(paragraph or "").strip()
            if text:
                result.append(self._paragraph(text, gap))
        closing = str(letter.get("closing") or "").strip()
        if not closing:
            name = str((self.resume.get("contact") or {}).get("fullName") or "").strip()
            closing = f"Best regards,\n{name}".strip()
        for line in closing.split("\n"):
            if line.strip():
                result.append(self._paragraph(line.strip(), 0))
        return result


def render_cover_letter_pdf(
    resume: dict[str, Any],
    config: TemplateConfig | None = None,
    role: str | None = None,
    company: str | None = None,
    today: date | None = None,
) -> bytes:
    layout = CoverLetterLayout(resume, config or DEFAULT_TEMPLATE, role, company, today or date.today())
    name = str((resume.get("contact") or {}).get("fullName") or "")
    info = PdfInfo(
        title=f"{name} Cover Letter",
        author=name,
        subject="Cover letter",
        creator="Resume Generator",
        producer="Resume Generator",
    )
    return write_pdf(layout.pages(), info)
