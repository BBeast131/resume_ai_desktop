"""A small PDF writer: pages of filled rectangles and text in the standard fonts.

That is all a resume needs. The standard 14 fonts are built into every PDF
reader, so nothing is embedded and every glyph maps straight back to its
character (WinAnsi), which is what an ATS needs to read the text.
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime

from app.documents.metrics import win_ansi_code
from app.documents.text import Line


def _num(value: float) -> str:
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def _rgb(colour: str) -> str:
    value = colour.lstrip("#")
    r, g, b = (int(value[i : i + 2], 16) / 255 for i in (0, 2, 4))
    return f"{_num(r)} {_num(g)} {_num(b)}"


def _pdf_text(value: str) -> str:
    """A text string for the document info: UTF-16 with a byte order mark, as hex."""
    return "<FEFF" + value.encode("utf-16-be").hex().upper() + ">"


@dataclass
class Page:
    width: float
    height: float
    ops: list[str] = field(default_factory=list)
    fonts: set[str] = field(default_factory=set)
    #: What was written where, for checks: (x, baseline from the top of the page, text).
    texts: list[tuple[float, float, str]] = field(default_factory=list)

    def rect(self, x: float, top: float, width: float, height: float, colour: str) -> None:
        """A filled rectangle; `top` is measured from the top of the page."""
        if width <= 0 or height <= 0:
            return
        y = self.height - top - height
        self.ops.append(f"{_rgb(colour)} rg {_num(x)} {_num(y)} {_num(width)} {_num(height)} re f")

    def line(self, line: Line, x: float, top: float) -> None:
        """One laid-out line of text whose line box starts at (x, top)."""
        if not line.glyphs:
            return
        baseline = self.height - (top + line.ascent)
        self.texts.append((x + line.x, top + line.ascent, line.text))
        parts = ["BT", f"1 0 0 1 {_num(x + line.x)} {_num(baseline)} Tm"]
        current = None
        items: list[str] = []
        hex_run = ""

        def flush() -> None:
            nonlocal hex_run
            if hex_run:
                items.append(f"<{hex_run}>")
                hex_run = ""

        for glyph in line.glyphs:
            style = glyph.style
            if style is not current:
                flush()
                if items:
                    parts.append(f"[{' '.join(items)}] TJ")
                    items = []
                if current is None or (style.font, style.size) != (current.font, current.size):
                    self.fonts.add(style.font)
                    parts.append(f"/{style.font} {_num(style.size)} Tf")
                if current is None or style.color != current.color:
                    parts.append(f"{_rgb(style.color)} rg")
                current = style
            code = win_ansi_code(glyph.char)
            hex_run += f"{code if code is not None else 63:02X}"
            natural = style.metrics.width(glyph.char) * style.size / 1000
            shift = glyph.advance + glyph.extra - natural
            if abs(shift) > 1e-6:
                flush()
                items.append(_num(-shift * 1000 / style.size))
        flush()
        if items:
            parts.append(f"[{' '.join(items)}] TJ")
        parts.append("ET")
        self.ops.append("\n".join(parts))


@dataclass
class PdfInfo:
    title: str = ""
    author: str = ""
    subject: str = ""
    creator: str = ""
    producer: str = ""


def write_pdf(pages: list[Page], info: PdfInfo, now: datetime | None = None) -> bytes:
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    fonts = sorted({name for page in pages for name in page.fonts})
    font_ids = {
        name: add(f"<< /Type /Font /Subtype /Type1 /BaseFont /{name} /Encoding /WinAnsiEncoding >>".encode())
        for name in fonts
    }
    font_dict = " ".join(f"/{name} {font_ids[name]} 0 R" for name in fonts)

    pages_id = len(objects) + 1
    objects.append(b"")  # the Pages object, filled in below
    page_ids = []
    for page in pages:
        stream = zlib.compress("\n".join(page.ops).encode("latin-1"))
        content_id = add(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_ids.append(
            add(
                (
                    f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {_num(page.width)} {_num(page.height)}] "
                    f"/Resources << /Font << {font_dict} >> >> /Contents {content_id} 0 R >>"
                ).encode()
            )
        )
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()
    catalog_id = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())

    stamp = (now or datetime.now(UTC)).strftime("D:%Y%m%d%H%M%SZ")
    entries = [
        ("Title", info.title),
        ("Author", info.author),
        ("Subject", info.subject),
        ("Creator", info.creator),
        ("Producer", info.producer),
    ]
    fields = " ".join(f"/{key} {_pdf_text(value)}" for key, value in entries if value)
    info_id = add(f"<< {fields} /CreationDate ({stamp}) /ModDate ({stamp}) >>".encode())

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R /Info {info_id} 0 R >>\n".encode()
    out += f"startxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)
