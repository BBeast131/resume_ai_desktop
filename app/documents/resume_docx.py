"""The resume as a Word document: the web app's `renderResumeDocx`, in Python.

Why a .docx at all: a PDF stores lines, not paragraphs, so Workday and other
parsers turn every wrapped bullet into a hard line break. A .docx stores each
bullet as ONE paragraph, so the parser gets whole sentences.

Rules kept from the web app, all deliberate:
  - every bullet, summary line and skill row is exactly one paragraph, with no
    manual line breaks inside it
  - bullets are real Word list items, not a typed "•"
  - single column, no tables, text boxes, headers, footers or images
  - a font every machine has (Arial / Times New Roman / Courier New)
  - the same template settings as the PDF: fonts, sizes, colours, margins,
    section order and labels

The package is written directly (a handful of XML parts), so nothing from a
Word template sneaks in.
"""

from __future__ import annotations

import io
import math
import zipfile
from datetime import UTC, datetime
from typing import Any
from xml.sax.saxutils import escape

from app.documents.template import DEFAULT_TEMPLATE, TemplateConfig, format_section_title

DOCX_MIME_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
WORD_FONT = {"Helvetica": "Arial", "Times-Roman": "Times New Roman", "Courier": "Courier New"}
PAGE = {"LETTER": (12240, 15840), "A4": (11906, 16838)}  # twentieths of a point
BULLETS_NUM_ID = 1
SEPARATOR = "  •  "

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _js_round(value: float) -> int:
    """Math.round, as the web app rounds: halves go up (Python's round() goes to even)."""
    return math.floor(value + 0.5)


def tw(points: float) -> int:
    """Points to twentieths of a point (spacing, margins, indents)."""
    return _js_round(points * 20)


def hp(points: float) -> int:
    """Points to half-points (font sizes)."""
    return _js_round(points * 2)


def _hex(colour: str) -> str:
    return colour.lstrip("#").upper()


def _clean(text: str) -> str:
    """Text Word can store: no control characters, line breaks become spaces."""
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    return "".join(ch for ch in text if ch >= " " and ch not in "\ufffe\uffff")


class _Doc:
    def __init__(self, config: TemplateConfig) -> None:
        self.c = config
        self.line = tw(config.font_size * config.line_height)
        self.body_align = "both" if config.justify_text else "left"
        self.paragraphs: list[str] = []

    # -- runs ---------------------------------------------------------------------------

    def run(
        self,
        text: str,
        *,
        bold: bool = False,
        italics: bool = False,
        colour: str | None = None,
        size: float | None = None,
        character_spacing: int | None = None,
        tab_before: bool = False,
    ) -> str:
        props = ""
        if bold:
            props += "<w:b/><w:bCs/>"
        if italics:
            props += "<w:i/><w:iCs/>"
        if colour:
            props += f'<w:color w:val="{_hex(colour)}"/>'
        if character_spacing is not None:
            props += f'<w:spacing w:val="{character_spacing}"/>'
        if size:
            props += f'<w:sz w:val="{hp(size)}"/><w:szCs w:val="{hp(size)}"/>'
        rpr = f"<w:rPr>{props}</w:rPr>" if props else ""
        tab = "<w:tab/>" if tab_before else ""
        return f'<w:r>{rpr}{tab}<w:t xml:space="preserve">{escape(_clean(text))}</w:t></w:r>'

    def dotted(self, parts: list[str | None], first: dict[str, Any] | None = None) -> list[str]:
        """Values joined by a tinted dot, like the PDF's separators."""
        present = [part for part in parts if part and part.strip()]
        runs: list[str] = []
        for index, part in enumerate(present):
            if index:
                runs.append(self.run(SEPARATOR, colour=self.c.rule_color))
            runs.append(self.run(part, **first) if index == 0 and first else self.run(part))
        return runs

    # -- paragraphs ---------------------------------------------------------------------

    def paragraph(
        self,
        runs: list[str],
        *,
        align: str | None = None,
        keep_next: bool = False,
        keep_lines: bool = False,
        numbered: bool = False,
        border: bool = False,
        tab_right: int | None = None,
        before: int | None = None,
        after: int | None = None,
        single: bool = False,
    ) -> None:
        props = ""
        if numbered:
            props += '<w:pStyle w:val="ListParagraph"/>'
        if keep_next:
            props += "<w:keepNext/>"
        if keep_lines:
            props += "<w:keepLines/>"
        if numbered:
            props += f'<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{BULLETS_NUM_ID}"/></w:numPr>'
        if border:
            props += (
                f'<w:pBdr><w:bottom w:val="single" w:color="{_hex(self.c.rule_color)}" w:sz="6" w:space="2"/></w:pBdr>'
            )
        if tab_right is not None:
            props += f'<w:tabs><w:tab w:val="right" w:pos="{tab_right}"/></w:tabs>'
        spacing = ""
        if after is not None:
            spacing += f' w:after="{after}"'
        if before is not None:
            spacing += f' w:before="{before}"'
        spacing += ' w:line="240" w:lineRule="auto"' if single else f' w:line="{self.line}" w:lineRule="exact"'
        props += f"<w:spacing{spacing}/>"
        if align:
            props += f'<w:jc w:val="{align}"/>'
        self.paragraphs.append(f"<w:p><w:pPr>{props}</w:pPr>{''.join(runs)}</w:p>")

    def bullet(self, text: str, last: bool) -> None:
        c = self.c
        self.paragraph(
            [self.run(text)],
            numbered=True,
            keep_lines=True,
            align=self.body_align,
            after=tw(c.entry_spacing if last else c.bullet_spacing),
        )

    def heading(self, label: str) -> None:
        c = self.c
        self.paragraph(
            [
                self.run(
                    format_section_title(label, c.section_title_style),
                    bold=True,
                    size=c.section_title_size,
                    character_spacing=20,
                )
            ],
            keep_next=True,
            border=c.section_title_rule,
            before=tw(c.section_spacing),
            after=tw(6),
            single=True,
        )


def build_document_xml(resume: dict[str, Any], config: TemplateConfig, role: str | None) -> tuple[str, str | None]:
    c = config
    d = _Doc(c)
    width, _height = PAGE.get(c.page_size, PAGE["LETTER"])
    content_width = width - 2 * tw(c.margin_horizontal)
    contact = resume.get("contact") or {}
    headline = str(contact.get("headline") or "").strip() or (role or "").strip() or None
    header_align = "center" if c.header_alignment == "center" else "left"

    # ---- header ----
    d.paragraph(
        [d.run(str(contact.get("fullName") or ""), bold=True, size=c.name_size)],
        align=header_align,
        after=tw(4),
        single=True,
    )
    if c.show_headline and headline:
        d.paragraph(
            [d.run(headline, bold=True, size=c.headline_size, colour=c.secondary_color)],
            align=header_align,
            after=tw(4),
            single=True,
        )
    parts = [contact.get(key) for key in ("location", "email", "phone", "linkedin", "website")]
    if any(parts):
        d.paragraph(
            d.dotted([str(part) if part else None for part in parts]), align=header_align, after=tw(4), single=True
        )

    # ---- sections ----
    for key in c.section_order:
        if key == "summary":
            summary = [str(line) for line in resume.get("summary") or []]
            if not summary:
                continue
            d.heading(c.labels.summary)
            if len(summary) == 1:
                d.paragraph([d.run(summary[0])], align=d.body_align)
            else:
                for index, text in enumerate(summary):
                    d.bullet(text, index == len(summary) - 1)
        elif key == "skills":
            skills = list(resume.get("skills") or [])
            if not skills:
                continue
            d.heading(c.labels.skills)
            for group in skills:
                items = ", ".join(str(item) for item in group.get("items") or [])
                d.paragraph(
                    [d.run(f"{group.get('category') or ''}: ", bold=True), d.run(items)], after=tw(c.bullet_spacing)
                )
        elif key == "experience":
            entries = list(resume.get("experience") or [])
            if not entries:
                continue
            d.heading(c.labels.experience)
            for entry in entries:
                dates = f"{entry.get('startDate') or ''} - {entry.get('endDate') or ''}"
                d.paragraph(
                    [
                        d.run(str(entry.get("role") or ""), bold=True, size=c.font_size + 3),
                        d.run(dates, bold=True, size=c.font_size + 0.4, tab_before=True),
                    ],
                    keep_next=True,
                    tab_right=content_width,
                    before=tw(4),
                    single=True,
                )
                d.paragraph(
                    d.dotted(
                        [str(entry.get("company") or ""), entry.get("location")],
                        {"bold": True, "colour": c.secondary_color, "size": c.font_size + 1},
                    ),
                    keep_next=True,
                )
                if entry.get("project"):
                    d.paragraph(
                        [d.run(f"Project: {entry['project']}", italics=True, size=c.font_size - 0.5)], keep_next=True
                    )
                bullets = [str(item) for item in entry.get("bullets") or []]
                for index, text in enumerate(bullets):
                    d.bullet(text, index == len(bullets) - 1)
        elif key == "projects":
            projects = list(resume.get("projects") or [])
            if not projects:
                continue
            d.heading(c.labels.projects)
            for entry in projects:
                bullets = [str(item) for item in entry.get("bullets") or []]
                description = entry.get("description")
                d.paragraph(
                    [d.run(str(entry.get("name") or ""), bold=True, size=c.font_size + 3)],
                    keep_next=bool(bullets) or bool(description),
                    before=tw(4),
                    single=True,
                )
                technologies = [str(item) for item in entry.get("technologies") or []]
                if technologies:
                    d.paragraph([d.run(", ".join(technologies), colour=c.secondary_color)], keep_next=True)
                if description:
                    d.paragraph([d.run(str(description))], align=d.body_align)
                for index, text in enumerate(bullets):
                    d.bullet(text, index == len(bullets) - 1)
        elif key == "education":
            education = list(resume.get("education") or [])
            if not education:
                continue
            d.heading(c.labels.education)
            for entry in education:
                dates = " - ".join(str(part) for part in (entry.get("startDate"), entry.get("endDate")) if part)
                degree = str(entry.get("degree") or "")
                field_ = entry.get("field")
                d.paragraph(
                    [d.run(f"{degree}, {field_}" if field_ else degree, bold=True, size=c.font_size + 3)],
                    keep_next=True,
                    before=tw(6),
                    single=True,
                )
                d.paragraph(
                    d.dotted(
                        [str(entry.get("institution") or ""), dates, entry.get("location")],
                        {"bold": True, "colour": c.secondary_color, "size": c.font_size + 1},
                    ),
                    after=tw(c.bullet_spacing),
                )

    page_w, page_h = PAGE.get(c.page_size, PAGE["LETTER"])
    margins = (
        f'<w:pgMar w:top="{tw(c.margin_top)}" w:right="{tw(c.margin_horizontal)}" '
        f'w:bottom="{tw(c.margin_bottom)}" w:left="{tw(c.margin_horizontal)}" w:header="708" w:footer="708" '
        'w:gutter="0"/>'
    )
    body = "".join(d.paragraphs)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W}" xmlns:r="{_R}"><w:body>{body}'
        f'<w:sectPr><w:pgSz w:w="{page_w}" w:h="{page_h}" w:orient="portrait"/>{margins}'
        '<w:pgNumType/><w:docGrid w:linePitch="360"/></w:sectPr></w:body></w:document>'
    )
    return xml, headline


def _styles_xml(config: TemplateConfig) -> str:
    c = config
    font_name = WORD_FONT.get(c.font_family, "Arial")
    line = tw(c.font_size * c.line_height)
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:styles xmlns:w="{_W}"><w:docDefaults><w:rPrDefault><w:rPr>'
        f'<w:rFonts w:ascii="{font_name}" w:cs="{font_name}" w:eastAsia="{font_name}" w:hAnsi="{font_name}"/>'
        f'<w:color w:val="{_hex(c.text_color)}"/><w:sz w:val="{hp(c.font_size)}"/><w:szCs w:val="{hp(c.font_size)}"/>'
        f'</w:rPr></w:rPrDefault><w:pPrDefault><w:pPr><w:spacing w:line="{line}" w:lineRule="exact"/></w:pPr>'
        "</w:pPrDefault></w:docDefaults>"
        '<w:style w:type="paragraph" w:styleId="Normal" w:default="1"><w:name w:val="Normal"/><w:qFormat/></w:style>'
        '<w:style w:type="character" w:styleId="DefaultParagraphFont" w:default="1">'
        '<w:name w:val="Default Paragraph Font"/><w:uiPriority w:val="1"/><w:semiHidden/><w:unhideWhenUsed/></w:style>'
        '<w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/>'
        '<w:basedOn w:val="Normal"/><w:qFormat/></w:style>'
        "</w:styles>"
    )


def _numbering_xml(config: TemplateConfig) -> str:
    c = config
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:numbering xmlns:w="{_W}"><w:abstractNum w:abstractNumId="1">'
        '<w:multiLevelType w:val="hybridMultilevel"/><w:lvl w:ilvl="0"><w:start w:val="1"/>'
        f'<w:numFmt w:val="bullet"/><w:lvlText w:val="{escape(c.bullet_character)}"/><w:lvlJc w:val="left"/>'
        f'<w:pPr><w:ind w:left="{tw(14)}" w:hanging="{tw(10)}"/></w:pPr>'
        f'<w:rPr><w:color w:val="{_hex(c.accent_color)}"/></w:rPr></w:lvl></w:abstractNum>'
        f'<w:num w:numId="{BULLETS_NUM_ID}"><w:abstractNumId w:val="1"/></w:num></w:numbering>'
    )


_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '<Override PartName="/word/styles.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
    '<Override PartName="/word/numbering.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
    '<Override PartName="/word/settings.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>'
    '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
    '<Override PartName="/docProps/app.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
    "</Types>"
)
_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/>'
    '<Relationship Id="rId2" '
    'Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" '
    'Target="docProps/core.xml"/>'
    '<Relationship Id="rId3" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" '
    'Target="docProps/app.xml"/>'
    "</Relationships>"
)
_DOCUMENT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
    'Target="styles.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" '
    'Target="numbering.xml"/>'
    '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" '
    'Target="settings.xml"/>'
    "</Relationships>"
)
_SETTINGS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<w:settings xmlns:w="{_W}"><w:compat>'
    '<w:compatSetting w:name="compatibilityMode" w:uri="http://schemas.microsoft.com/office/word" w:val="15"/>'
    "</w:compat></w:settings>"
)
_APP = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
    "<Application>Resume AI</Application></Properties>"
)


def _core_xml(title: str, creator: str, now: datetime) -> str:
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{escape(_clean(title))}</dc:title><dc:creator>{escape(_clean(creator))}</dc:creator>"
        "<dc:description>Resume</dc:description><cp:revision>1</cp:revision>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{stamp}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{stamp}</dcterms:modified>'
        "</cp:coreProperties>"
    )


def render_resume_docx(
    resume: dict[str, Any], config: TemplateConfig | None = None, role: str | None = None, now: datetime | None = None
) -> bytes:
    c = config or DEFAULT_TEMPLATE
    document, headline = build_document_xml(resume, c, role)
    name = str((resume.get("contact") or {}).get("fullName") or "")
    title = f"{name} Resume" + (f" - {headline}" if headline else "")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", _CONTENT_TYPES)
        package.writestr("_rels/.rels", _ROOT_RELS)
        package.writestr("docProps/core.xml", _core_xml(title, name, now or datetime.now(UTC)))
        package.writestr("docProps/app.xml", _APP)
        package.writestr("word/document.xml", document)
        package.writestr("word/_rels/document.xml.rels", _DOCUMENT_RELS)
        package.writestr("word/styles.xml", _styles_xml(c))
        package.writestr("word/numbering.xml", _numbering_xml(c))
        package.writestr("word/settings.xml", _SETTINGS)
    return buffer.getvalue()
