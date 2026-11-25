"""The resume PDF: the web app's "Modern Blue" layout, drawn on the desktop.

This mirrors `packages/resume-pdf/src/ResumeDocument.tsx` and `styles.ts` in
the web app: the same template settings, the same text engine (see text.py)
and the same pagination, so the file matches the one the web app makes.

Layout rules carried over from the web app:
  - single column, real text, standard PDF fonts, nothing conveyed by colour
  - every section is a flat run of small blocks that never split across a
    page: [heading + first row] [row] ... and [role + company + first
    bullet] [bullet] ...; a block that does not fit moves to the next page
  - empty sections are left out
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.documents.pdf_writer import Page, PdfInfo, write_pdf
from app.documents.template import DEFAULT_TEMPLATE, TemplateConfig, format_section_title
from app.documents.text import Line, Paragraph, Span, Style

PAGE_SIZES = {"LETTER": (612.0, 792.0), "A4": (595.28, 841.89)}
SEPARATOR = "  •  "
EDGE = 0.001  # points


@dataclass
class Block:
    """One unbreakable unit placed directly on the page."""

    height: float
    draw: list[Callable[[Page, float, float], None]] = field(default_factory=list)
    margin_top: float = 0.0
    margin_bottom: float = 0.0


@dataclass
class _Builder:
    """Draw calls collected relative to the block's top-left corner."""

    calls: list[Callable[[Page, float, float], None]] = field(default_factory=list)

    def rect(self, x: float, y: float, width: float, height: float, colour: str) -> None:
        self.calls.append(lambda page, ox, oy: page.rect(ox + x, oy + y, width, height, colour))

    def lines(self, lines: list[Line], x: float, y: float) -> float:
        top = y
        for line in lines:
            self.calls.append(self._line_call(line, x, top))
            top += line.height
        return top - y

    @staticmethod
    def _line_call(line: Line, x: float, top: float) -> Callable[[Page, float, float], None]:
        return lambda page, ox, oy: page.line(line, ox + x, oy + top)

    def text(self, spans: list[Span], x: float, y: float, width: float, align: str = "left") -> float:
        """A Text that fills `width` (a column child, or a flex: 1 child of a row)."""
        return self.lines(Paragraph(spans, align).layout(width), x, y)


def _measure(spans: list[Span], available: float, align: str = "left") -> tuple[list[Line], float, float]:
    """A Text sized to its content (react-pdf's AtMost measure): lines, width and alignment offset."""
    lines = Paragraph(spans, align).layout(available)
    width = max((line.x_advance for line in lines), default=0.0)
    factor = {"center": 0.5, "right": 1.0}.get(align, 0.0)
    return lines, min(available, width), (available - width) * factor


class ResumeLayout:
    def __init__(self, resume: dict[str, Any], config: TemplateConfig, role: str | None) -> None:
        self.resume = resume
        self.c = config
        self.page_width, self.page_height = PAGE_SIZES.get(config.page_size, PAGE_SIZES["LETTER"])
        self.width = self.page_width - 2 * config.margin_horizontal
        c = config
        body_line = c.font_size * c.line_height
        self.body = Style(c.font_family, c.font_size, c.text_color, body_line)
        self.separator = Style(c.font_family, c.font_size, c.rule_color, body_line)
        contact = resume.get("contact") or {}
        self.headline = (str(contact.get("headline") or "").strip() or (role or "").strip()) or None

    # -- styles ---------------------------------------------------------------------------

    def _style(
        self,
        *,
        size: float,
        line_height: float,
        bold: bool = True,
        colour: str | None = None,
        letter_spacing: float = 0.0,
        italic: bool = False,
    ) -> Style:
        c = self.c
        name = c.italic_font if italic else (c.bold_font if bold else c.font_family)
        return Style(name, size, colour or c.text_color, size * line_height if line_height else 0, letter_spacing)

    @property
    def role_style(self) -> Style:
        return self._style(size=self.c.font_size + 3, line_height=1.25)

    @property
    def organisation_style(self) -> Style:
        return self._style(size=self.c.font_size + 1, line_height=1.3, colour=self.c.secondary_color)

    def _sep(self, style: Style | None = None) -> Span:
        base = style or self.body
        return Span(SEPARATOR, Style(self.c.font_family, base.size, self.c.rule_color, base.line_height))

    # -- shared pieces --------------------------------------------------------------------

    def _heading(self, b: _Builder, label: str, y: float) -> float:
        """Section title trailed by a rule; returns the height used (with its bottom margin)."""
        c = self.c
        style = self._style(size=c.section_title_size, line_height=1.2, letter_spacing=1.4)
        lines, width, offset = _measure([Span(format_section_title(label, c.section_title_style), style)], self.width)
        height = sum(line.height for line in lines)
        b.lines(lines, -offset, y)
        if c.section_title_rule:
            rule_x = width + 10
            b.rect(rule_x, y + (height - 1) / 2, self.width - rule_x, 1, c.rule_color)
        return height + 7

    def _divider(self, b: _Builder, y: float, x: float = 0.0) -> float:
        if not self.c.entry_dividers:
            return 0.0
        b.rect(x, y, self.width - x, 0.7, self.c.divider_color)
        return 0.7

    def _bullet(self, b: _Builder, text: str, x: float, y: float, width: float) -> float:
        """A bullet row without its top margin: marker column then justified text."""
        c = self.c
        marker = Style(c.bold_font, c.font_size, c.accent_color, self.body.line_height)
        text_x = x + 8 + 10
        marker_height = b.text([Span(c.bullet_character, marker)], x + 8, y, 10)
        align = "justify" if c.justify_text else "left"
        text_height = b.text([Span(text, self.body)], text_x, y, width - 18, align)
        return max(marker_height, text_height)

    def _bullet_block(self, text: str, padding_bottom: float = 0.0, margin_bottom: float = 0.0) -> Block:
        b = _Builder()
        height = self._bullet(b, text, 0, 0, self.width)
        return Block(height + padding_bottom, b.calls, self.c.bullet_spacing, margin_bottom)

    # -- header ---------------------------------------------------------------------------

    def header(self) -> Block:
        c = self.c
        contact = self.resume.get("contact") or {}
        align = c.header_alignment
        b = _Builder()
        y = b.text(
            [
                Span(
                    str(contact.get("fullName") or ""),
                    self._style(size=c.name_size, line_height=1.18, letter_spacing=0.2),
                )
            ],
            0,
            0,
            self.width,
            align,
        )
        if c.header_divider and c.show_headline and self.headline:
            y += 5
            rule_x = (self.width - 64) / 2 if align == "center" else 0
            b.rect(rule_x, y, 64, 1.6, c.accent_color)
            y += 1.6 + 5
        if c.show_headline and self.headline:
            style = self._style(size=c.headline_size, line_height=1.25, colour=c.secondary_color)
            y += b.text([Span(self.headline, style)], 0, y, self.width, align) + 5
        parts = [str(contact.get(key) or "").strip() for key in ("location", "email", "phone", "linkedin", "website")]
        parts = [part for part in parts if part]
        if parts:
            style = self._style(size=c.font_size + 0.4, line_height=1.3)
            spans: list[Span] = []
            for index, part in enumerate(parts):
                if index:
                    spans.append(self._sep(style))
                spans.append(Span(part, style))
            y += b.text(spans, 0, y, self.width, align)
        return Block(y, b.calls, 0, c.section_spacing)

    # -- sections -------------------------------------------------------------------------

    def summary(self, lines: list[str]) -> list[Block]:
        c = self.c
        label = c.labels.summary
        if len(lines) == 1:
            b = _Builder()
            y = self._heading(b, label, 0)
            box_top = y
            align = "justify" if c.justify_text else "left"
            inner = b.text([Span(lines[0], self.body)], 3 + 12, box_top + 9, self.width - 27, align)
            box_height = 9 + inner + 9
            b.calls.insert(0, self._box_call(box_top, box_height))
            return [Block(box_top + box_height, b.calls, 0, c.section_spacing)]

        blocks = []
        last = len(lines) - 1
        for index, line in enumerate(lines):
            b = _Builder()
            y = self._heading(b, label, 0) if index == 0 else 0.0
            pad_top = 9.0 if index == 0 else 0.0
            pad_bottom = 9.0 if index == last else 0.0
            row = self._bullet(b, line, 3 + 12, y + pad_top + c.bullet_spacing, self.width - 27)
            box_height = pad_top + c.bullet_spacing + row + pad_bottom
            b.calls.insert(0, self._box_call(y, box_height))
            blocks.append(Block(y + box_height, b.calls, 0, c.section_spacing if index == last else 0))
        return blocks

    def _box_call(self, top: float, height: float) -> Callable[[Page, float, float], None]:
        c = self.c
        width = self.width

        def draw(page: Page, ox: float, oy: float) -> None:
            page.rect(ox, oy + top, width, height, c.summary_background)
            page.rect(ox, oy + top, 3, height, c.accent_color)

        return draw

    def skills(self, groups: list[dict[str, Any]]) -> list[Block]:
        c = self.c
        blocks = []
        for index, group in enumerate(groups):
            b = _Builder()
            y = self._heading(b, c.labels.skills, 0) if index == 0 else self._divider(b, 0)
            label_style = Style(c.bold_font, c.font_size, c.text_color, self.body.line_height)
            items = ", ".join(str(item) for item in group.get("items") or [])
            first = b.text([Span(str(group.get("category") or ""), label_style)], 0, y + 5, c.skill_label_width - 10)
            second = b.text([Span(items, self.body)], c.skill_label_width, y + 5, self.width - c.skill_label_width)
            height = y + 5 + max(first, second) + 5
            blocks.append(Block(height, b.calls, 0, c.section_spacing if index == len(groups) - 1 else 0))
        return blocks

    def _entries(
        self,
        label: str,
        entries: list[dict[str, Any]],
        lead: Callable[[_Builder, dict[str, Any], float], float],
        bullets_key: str = "bullets",
    ) -> list[Block]:
        c = self.c
        blocks: list[Block] = []
        for index, entry in enumerate(entries):
            bullets = [str(item) for item in entry.get(bullets_key) or []]
            last_entry = index == len(entries) - 1
            end_margin = c.section_spacing if last_entry else 0.0
            b = _Builder()
            y = self._heading(b, label, 0) if index == 0 else self._divider(b, 0)
            y += 2  # the entry's top padding
            y += lead(b, entry, y)
            if bullets:
                y += c.bullet_spacing
                y += self._bullet(b, bullets[0], 0, y, self.width)
            rest = bullets[1:]
            if rest:
                blocks.append(Block(y, b.calls))
                for number, bullet in enumerate(rest):
                    end = number == len(rest) - 1
                    blocks.append(self._bullet_block(bullet, c.entry_spacing if end else 0, end_margin if end else 0))
            else:
                blocks.append(Block(y + c.entry_spacing, b.calls, 0, end_margin))
        return blocks

    def experience(self, entries: list[dict[str, Any]]) -> list[Block]:
        c = self.c

        def lead(b: _Builder, entry: dict[str, Any], top: float) -> float:
            meta_style = self._style(size=c.font_size + 0.4, line_height=1.3)
            dates = f"{entry.get('startDate') or ''} - {entry.get('endDate') or ''}"
            meta_lines, meta_width, meta_offset = _measure([Span(dates, meta_style)], self.width, "right")
            role_height = b.text(
                [Span(str(entry.get("role") or ""), self.role_style)], 0, top, self.width - meta_width - 10
            )
            meta_height = b.lines(meta_lines, self.width - meta_width - meta_offset, top)
            y = top + max(meta_height, role_height)
            spans = [Span(str(entry.get("company") or ""), self.organisation_style)]
            location = str(entry.get("location") or "")
            if location:
                spans += [self._sep(), Span(location, self.body)]
            y += b.text(spans, 0, y, self.width)
            project = str(entry.get("project") or "")
            if project:
                style = Style(c.italic_font, c.font_size - 0.5, c.text_color, self.body.line_height)
                y += 2 + b.text([Span(f"Project: {project}", style)], 0, y + 2, self.width)
            return y - top

        return self._entries(c.labels.experience, entries, lead)

    def projects(self, entries: list[dict[str, Any]]) -> list[Block]:
        c = self.c

        def lead(b: _Builder, entry: dict[str, Any], top: float) -> float:
            y = top + b.text([Span(str(entry.get("name") or ""), self.role_style)], 0, top, self.width)
            technologies = [str(item) for item in entry.get("technologies") or []]
            if technologies:
                y += b.text([Span(", ".join(technologies), self.organisation_style)], 0, y, self.width)
            description = str(entry.get("description") or "")
            if description:
                align = "justify" if c.justify_text else "left"
                y += b.text([Span(description, self.body)], 0, y, self.width, align)
            return y - top

        return self._entries(c.labels.projects, entries, lead)

    def education(self, entries: list[dict[str, Any]]) -> list[Block]:
        c = self.c
        blocks = []
        for index, entry in enumerate(entries):
            b = _Builder()
            y = self._heading(b, c.labels.education, 0) if index == 0 else self._divider(b, 0)
            y += 2
            dates = " — ".join(str(part) for part in (entry.get("startDate"), entry.get("endDate")) if part)
            degree = str(entry.get("degree") or "")
            field_ = str(entry.get("field") or "")
            degree_line = f"{degree}, {field_}" if field_ else degree
            y += b.text([Span(degree_line, self.role_style)], 15, y, self.width - 15)
            spans = [Span(str(entry.get("institution") or ""), self.organisation_style)]
            location = str(entry.get("location") or "")
            if dates or location:
                spans.append(self._sep())
            for number, part in enumerate(part for part in (dates, location) if part.strip()):
                if number:
                    spans.append(self._sep())
                spans.append(Span(part, self.body))
            y += b.text(spans, 15, y, self.width - 15)
            y += c.entry_spacing
            blocks.append(Block(y, b.calls, 0, c.section_spacing if index == len(entries) - 1 else 0))
        return blocks

    # -- the document ---------------------------------------------------------------------

    def blocks(self) -> list[Block]:
        r = self.resume
        result = [self.header()]
        for key in self.c.section_order:
            if key == "summary" and r.get("summary"):
                result += self.summary([str(line) for line in r["summary"]])
            elif key == "skills" and r.get("skills"):
                result += self.skills(list(r["skills"]))
            elif key == "experience" and r.get("experience"):
                result += self.experience(list(r["experience"]))
            elif key == "projects" and r.get("projects"):
                result += self.projects(list(r["projects"]))
            elif key == "education" and r.get("education"):
                result += self.education(list(r["education"]))
        return result

    def pages(self) -> list[Page]:
        c = self.c
        wrap_area = self.page_height - c.margin_bottom
        content_area = self.page_height - c.margin_bottom - c.margin_top
        pages = [Page(self.page_width, self.page_height)]
        y = c.margin_top
        on_page = 0
        for block in self.blocks():
            top = y + block.margin_top
            too_tall = block.height > content_area
            # A block that ends exactly on the limit moves on, as it does on the web (react-pdf's
            # layout runs in 32-bit floats, so "exactly" there always lands just past the limit).
            does_not_fit = top + block.height > wrap_area - EDGE
            margin_spills = top + block.height + block.margin_bottom > wrap_area - EDGE
            if on_page and not too_tall and (does_not_fit or margin_spills):
                pages.append(Page(self.page_width, self.page_height))
                y = c.margin_top
                top = y + block.margin_top
                on_page = 0
            for draw in block.draw:
                draw(pages[-1], c.margin_horizontal, top)
            on_page += 1
            y = top + block.height + block.margin_bottom
        return pages


def render_resume_pdf(resume: dict[str, Any], config: TemplateConfig | None = None, role: str | None = None) -> bytes:
    layout = ResumeLayout(resume, config or DEFAULT_TEMPLATE, role)
    name = str((resume.get("contact") or {}).get("fullName") or "")
    title = f"{name} Resume" + (f" - {layout.headline}" if layout.headline else "")
    info = PdfInfo(title=title, author=name, subject="Resume", creator="Resume Generator", producer="Resume Generator")
    return write_pdf(layout.pages(), info)
