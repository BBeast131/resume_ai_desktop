"""Resume PDF and DOCX made on this PC: the same layout as the web app's renderer."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest
from docx import Document
from pypdf import PdfReader

from app.documents import render_document
from app.documents.filename import build_resume_filename, sanitize_filename_part
from app.documents.resume_docx import render_resume_docx
from app.documents.resume_pdf import ResumeLayout, render_resume_pdf
from app.documents.template import DEFAULT_TEMPLATE, format_section_title, parse_template_config
from app.documents.text import Paragraph, Span, Style, printable
from app.services.documents import DocumentError, DocumentService
from tests.factories import ACCOUNT, RESUME

FIXTURES = Path(__file__).parent / "fixtures" / "resumes"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def drawn_lines(resume: dict, role: str) -> tuple[int, list[tuple[int, float, float, str]]]:
    """Every text line this PC draws, merged per baseline the way a PDF reader sees it."""
    pages = ResumeLayout(resume, DEFAULT_TEMPLATE, role).pages()
    merged: dict[tuple[int, float], list[tuple[float, str]]] = {}
    for number, page in enumerate(pages):
        for x, baseline, text in page.texts:
            merged.setdefault((number, round(baseline, 2)), []).append((x, text))
    lines = []
    for (number, baseline), parts in sorted(merged.items()):
        parts.sort()
        lines.append((number, baseline, round(parts[0][0], 2), "".join(text for _x, text in parts)))
    return len(pages), lines


# ---------------------------------------------------------------------------
# The PDF matches the web app's, line for line
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["full", "single_summary", "long", "page_edge"])
def test_pdf_lines_match_the_web_apps_renderer(name):
    """Recorded from the web app's own PDF (packages/resume-pdf): same breaks, positions and pages."""
    expected = json.loads((FIXTURES / f"{name}.web.json").read_text(encoding="utf-8"))
    pages, lines = drawn_lines(load(name), "Fallback Role")
    assert pages == expected["pages"]
    assert len(lines) == len(expected["lines"])
    for mine, web in zip(lines, expected["lines"], strict=True):
        page, baseline, x, text = web
        if name == "page_edge" and page == 0 and baseline < 110:
            # The web app adds a stray hyphen where the contact line wraps after a dot ("•-"); not copied.
            assert mine[3].rstrip("-") == text.rstrip("-")
            continue
        assert mine[0] == page and mine[3] == text
        assert abs(mine[1] - baseline) < 0.05, (mine, web)
        assert abs(mine[2] - x) < 0.05 or "•-" in text, (mine, web)


def test_a_block_that_ends_exactly_at_the_bottom_moves_to_the_next_page():
    # page_edge.json was picked because one bullet ends exactly on the bottom margin; the web
    # app moves it on, so the page starts with it.
    _pages, lines = drawn_lines(load("page_edge"), "Fallback Role")
    first_on_page_two = next(line for line in lines if line[0] == 1)
    assert first_on_page_two[3].startswith("•")


def test_pdf_is_valid_readable_text_and_carries_the_metadata():
    data = render_resume_pdf(load("full"), role="Lead AI Engineer")
    reader = PdfReader(io.BytesIO(data))
    assert len(reader.pages) == 2
    assert reader.metadata.title == "Anthony Fox Resume - Lead AI Engineer"
    assert reader.metadata.author == "Anthony Fox"
    text = "".join(page.extract_text() for page in reader.pages)
    for words in ("Anthony Fox", "retrieval-augmented", "06/2022 - Present", "M.S."):
        assert words in text
    # Section titles are letter-spaced as on the web, so a reader may space their letters out.
    assert "PROFESSIONALEXPERIENCE" in text.replace(" ", "")
    # No word is split with a hyphen at a line break (it would hide keywords from an ATS).
    assert "-\n" not in text.replace("- \n", "")


def test_the_headline_falls_back_to_the_role():
    resume = json.loads(json.dumps(RESUME))
    resume["contact"].pop("headline")
    layout = ResumeLayout(resume, DEFAULT_TEMPLATE, "Platform Engineer")
    texts = [text for page in layout.pages() for _x, _y, text in page.texts]
    assert "Platform Engineer" in texts


def test_the_template_changes_the_document():
    config = parse_template_config(
        {"pageSize": "A4", "fontFamily": "Times-Roman", "accentColor": "#B42318", "sectionOrder": ["experience"]}
    )
    data = render_resume_pdf(load("full"), config)
    page = PdfReader(io.BytesIO(data)).pages[0]
    assert round(float(page.mediabox.width), 2) == 595.28
    content = page.get_contents().get_data()
    assert b"/Times-Bold" in content and b"0.7059 0.1373 0.0941 rg" in content
    text = page.extract_text().replace(" ", "")
    assert "PROFESSIONALEXPERIENCE" in text and "SUMMARY" not in text and "CORESKILLS" not in text


# ---------------------------------------------------------------------------
# Text engine
# ---------------------------------------------------------------------------


def test_text_outside_the_standard_fonts_is_replaced_not_garbled():
    assert printable("José Núñez — 4\u21925 \u2265 3\u2009x\u200b\n") == "José Núñez — 4->5 >= 3 x "
    assert printable("北京") == "??"


def test_a_justified_paragraph_fills_the_width_except_its_last_line():
    style = Style("Helvetica", 9, "#101828", 12.42)
    lines = Paragraph([Span("word " * 60, style)], "justify").layout(300)
    assert len(lines) > 2
    for line in lines[:-1]:
        trailing = line.glyphs[-1].advance if line.glyphs[-1].space else 0.0
        assert abs(line.x_advance - trailing - 300) < 0.01
    assert lines[-1].x_advance < 300


def test_words_are_never_split():
    style = Style("Helvetica", 9, "#101828", 12.42)
    long_word = "x" * 120
    lines = Paragraph([Span(f"a {long_word} b", style)], "left").layout(100)
    assert any(line.text.strip() == long_word for line in lines)


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------


def test_docx_has_one_paragraph_per_bullet_and_real_list_items():
    resume = load("full")
    data = render_resume_docx(resume, role="Lead AI Engineer")
    root = ElementTree.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml"))
    paragraphs = list(root.iter(f"{W}p"))
    texts = ["".join(t.text or "" for t in p.iter(f"{W}t")) for p in paragraphs]
    for bullet in resume["experience"][0]["bullets"]:
        index = texts.index(bullet)
        assert paragraphs[index].find(f"{W}pPr/{W}numPr") is not None
    assert not list(root.iter(f"{W}br"))  # no manual line breaks anywhere
    assert not list(root.iter(f"{W}tbl"))  # no tables

    # Word (and python-docx) can open it.
    document = Document(io.BytesIO(data))
    assert document.core_properties.title == "Anthony Fox Resume - Lead AI Engineer"
    assert document.paragraphs[0].text == "Anthony Fox"


def test_docx_follows_the_template():
    config = parse_template_config({"fontFamily": "Courier", "labels": {"skills": "Toolbox"}})
    data = render_resume_docx(load("full"), config)
    package = zipfile.ZipFile(io.BytesIO(data))
    assert b'w:ascii="Courier New"' in package.read("word/styles.xml")
    assert b"TOOLBOX" in package.read("word/document.xml")


# ---------------------------------------------------------------------------
# Template and file names
# ---------------------------------------------------------------------------


def test_template_defaults_partial_values_and_bad_rows():
    assert parse_template_config(None) == DEFAULT_TEMPLATE
    assert parse_template_config({}) == DEFAULT_TEMPLATE
    partial = parse_template_config({"fontSize": 10, "labels": {"summary": " Profile "}, "unknown": 1})
    assert partial.font_size == 10 and partial.labels.summary == "Profile" and partial.labels.skills == "Core Skills"
    # One invalid value: the whole row falls back, as the web app does.
    assert parse_template_config({"fontSize": 10, "accentColor": "blue"}) == DEFAULT_TEMPLATE
    assert parse_template_config({"fontSize": 99}) == DEFAULT_TEMPLATE
    assert format_section_title("core skills", "capitalize") == "Core Skills"


def test_file_names_match_the_web_app():
    assert (
        build_resume_filename("Anthony Fox", "OpenAI", "Lead AI Engineer") == "Anthony Fox_Lead AI Engineer_OpenAI.pdf"
    )
    assert build_resume_filename("Anthony Fox", "Capital One", "Senior Data Engineer") == (
        "Anthony Fox_Senior Data Engineer_Capital One.pdf"
    )
    assert build_resume_filename("Anthony Fox", None, None) == "Anthony Fox.pdf"
    assert build_resume_filename("***", None, None) == "Candidate.pdf"
    assert build_resume_filename("Anthony Fox", "../../../etc", "Engineer") == "Anthony Fox_Engineer_etc.pdf"
    assert build_resume_filename("José Núñez", "Acme", "Dev", ".docx") == "Jose Nunez_Dev_Acme.docx"
    assert sanitize_filename_part("CON") == "CON file"
    _content, name = render_document(load("full"), DEFAULT_TEMPLATE, "Acme", None, "docx")
    assert name == "Anthony Fox_Lead AI Engineer_Acme.docx"  # no role: the headline names it


# ---------------------------------------------------------------------------
# The service: template from Supabase, offline use, bad records
# ---------------------------------------------------------------------------


async def test_the_service_works_without_any_connection(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.documents.user_data_dir", lambda _user: tmp_path)

    async def offline():
        raise ConnectionError("no network")

    service = DocumentService(ACCOUNT, offline)
    document = await service.get(
        record_id="r1", resume_json=json.dumps(RESUME), company="Acme", role="Engineer", fmt="pdf"
    )
    assert document.path.read_bytes().startswith(b"%PDF") and document.filename == "Anthony Fox_Engineer_Acme.pdf"
    assert await service.template() == DEFAULT_TEMPLATE


async def test_the_last_template_read_is_kept_for_offline_use(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.documents.user_data_dir", lambda _user: tmp_path)

    async def online():
        return {"accentColor": "#B42318"}

    assert (await DocumentService(ACCOUNT, online).template()).accent_color == "#B42318"

    async def offline():
        raise ConnectionError("no network")

    # A new session that cannot reach Supabase uses the template stored last time.
    assert (await DocumentService(ACCOUNT, offline).template()).accent_color == "#B42318"


async def test_a_damaged_record_is_reported_not_rendered(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.documents.user_data_dir", lambda _user: tmp_path)
    service = DocumentService(ACCOUNT)
    with pytest.raises(DocumentError, match="damaged"):
        await service.get(record_id="r1", resume_json="{not json", company="", role="", fmt="pdf")
    with pytest.raises(DocumentError, match="resume format"):
        await service.get(record_id="r1", resume_json='{"contact": {}}', company="", role="", fmt="docx")
