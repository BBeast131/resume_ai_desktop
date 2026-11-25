"""Font metrics for the standard PDF fonts, read from Adobe's AFM files.

The web app renders with pdfkit's copy of the same AFM files, so a line here
measures exactly what it measures there: glyph widths plus the font's kerning
pairs. Text is encoded as WinAnsi, the encoding pdfkit gives the standard fonts.

(The AFM files are Adobe's Core 14 metrics, free to use and redistribute.)
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

#: The glyph name for each WinAnsi byte (pdfkit's table).
_WIN_ANSI_NAMES = (
    ".notdef .notdef .notdef .notdef .notdef .notdef .notdef .notdef "
    ".notdef .notdef .notdef .notdef .notdef .notdef .notdef .notdef "
    ".notdef .notdef .notdef .notdef .notdef .notdef .notdef .notdef "
    ".notdef .notdef .notdef .notdef .notdef .notdef .notdef .notdef "
    "space exclam quotedbl numbersign dollar percent ampersand quotesingle "
    "parenleft parenright asterisk plus comma hyphen period slash "
    "zero one two three four five six seven "
    "eight nine colon semicolon less equal greater question "
    "at A B C D E F G "
    "H I J K L M N O "
    "P Q R S T U V W "
    "X Y Z bracketleft backslash bracketright asciicircum underscore "
    "grave a b c d e f g "
    "h i j k l m n o "
    "p q r s t u v w "
    "x y z braceleft bar braceright asciitilde .notdef "
    "Euro .notdef quotesinglbase florin quotedblbase ellipsis dagger daggerdbl "
    "circumflex perthousand Scaron guilsinglleft OE .notdef Zcaron .notdef "
    ".notdef quoteleft quoteright quotedblleft quotedblright bullet endash emdash "
    "tilde trademark scaron guilsinglright oe .notdef zcaron ydieresis "
    "space exclamdown cent sterling currency yen brokenbar section "
    "dieresis copyright ordfeminine guillemotleft logicalnot hyphen registered macron "
    "degree plusminus twosuperior threesuperior acute mu paragraph periodcentered "
    "cedilla onesuperior ordmasculine guillemotright onequarter onehalf threequarters questiondown "
    "Agrave Aacute Acircumflex Atilde Adieresis Aring AE Ccedilla "
    "Egrave Eacute Ecircumflex Edieresis Igrave Iacute Icircumflex Idieresis "
    "Eth Ntilde Ograve Oacute Ocircumflex Otilde Odieresis multiply "
    "Oslash Ugrave Uacute Ucircumflex Udieresis Yacute Thorn germandbls "
    "agrave aacute acircumflex atilde adieresis aring ae ccedilla "
    "egrave eacute ecircumflex edieresis igrave iacute icircumflex idieresis "
    "eth ntilde ograve oacute ocircumflex otilde odieresis divide "
    "oslash ugrave uacute ucircumflex udieresis yacute thorn ydieresis "
).split()

#: Unicode code points that WinAnsi stores in 0x80-0x9F (pdfkit's WIN_ANSI_MAP).
_WIN_ANSI_MAP = {
    402: 131,
    8211: 150,
    8212: 151,
    8216: 145,
    8217: 146,
    8218: 130,
    8220: 147,
    8221: 148,
    8222: 132,
    8224: 134,
    8225: 135,
    8226: 149,
    8230: 133,
    8364: 128,
    8240: 137,
    8249: 139,
    8250: 155,
    710: 136,
    8482: 153,
    338: 140,
    339: 156,
    732: 152,
    352: 138,
    353: 154,
    376: 159,
    381: 142,
    382: 158,
}

#: The fonts a template may use (regular, bold and italic of each family).
FONT_NAMES = (
    "Helvetica",
    "Helvetica-Bold",
    "Helvetica-Oblique",
    "Times-Roman",
    "Times-Bold",
    "Times-Italic",
    "Courier",
    "Courier-Bold",
    "Courier-Oblique",
)


def _fonts_dir() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    return base / "app" / "documents" / "fonts"


def win_ansi_code(char: str) -> int | None:
    """The WinAnsi byte for one character, or None when the standard fonts cannot show it."""
    point = ord(char)
    code = _WIN_ANSI_MAP.get(point, point)
    if 32 <= code <= 255 and _WIN_ANSI_NAMES[code] != ".notdef":
        return code
    return None


@dataclass(frozen=True)
class FontMetrics:
    name: str
    ascender: float
    descender: float
    widths: dict[str, float] = field(repr=False)
    kerning: dict[tuple[str, str], float] = field(repr=False)

    def glyph(self, char: str) -> str:
        code = win_ansi_code(char)
        return _WIN_ANSI_NAMES[code] if code is not None else ".notdef"

    def advances(self, text: str) -> list[float]:
        """Each character's advance in 1/1000 em: its width plus the kerning to the next one."""
        glyphs = [self.glyph(char) for char in text]
        result = []
        for index, glyph in enumerate(glyphs):
            advance = self.widths.get(glyph, 0.0)
            if index + 1 < len(glyphs):
                advance += self.kerning.get((glyph, glyphs[index + 1]), 0.0)
            result.append(advance)
        return result

    def width(self, char: str) -> float:
        return self.widths.get(self.glyph(char), 0.0)


@cache
def font(name: str) -> FontMetrics:
    if name not in FONT_NAMES:
        raise ValueError(f"not a standard font: {name}")
    widths: dict[str, float] = {}
    kerning: dict[tuple[str, str], float] = {}
    ascender = descender = 0.0
    for line in (_fonts_dir() / f"{name}.afm").read_text(encoding="latin-1").splitlines():
        if line.startswith("C "):
            parts = {}
            for item in line.split(";"):
                bits = item.split()
                if len(bits) >= 2:
                    parts[bits[0]] = bits[1]
            if "N" in parts and "WX" in parts:
                widths[parts["N"]] = float(parts["WX"])
        elif line.startswith("KPX "):
            _, left, right, amount = line.split()[:4]
            kerning[(left, right)] = float(amount)
        elif line.startswith("Ascender "):
            ascender = float(line.split()[1])
        elif line.startswith("Descender "):
            descender = float(line.split()[1])
    return FontMetrics(name, ascender, descender, widths, kerning)
