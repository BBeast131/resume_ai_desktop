"""Text layout for the PDF: line breaking and justification as the web app's renderer does it.

The web app renders resumes with @react-pdf/renderer. Its text engine
(@react-pdf/textkit) breaks lines with the Knuth & Plass algorithm and
justifies them by stretching the spaces first and the letters after that.
This module is a faithful port of those steps, so a paragraph breaks into the
same lines here as on the web, and a page breaks in the same place.

Words are split on spaces only and are never hyphenated (the web app turns
hyphenation off: a hyphen at a line break hides keywords from an ATS).
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field

from app.documents.metrics import FontMetrics, font, win_ansi_code

INFINITY = 10000.0
TOLERANCE_STEPS = 5
TOLERANCE_LIMIT = 50
HYPHEN_WIDTH = 5.0  # textkit's width for a hyphenation penalty, in points

# Characters the standard fonts cannot show, mapped to ones they can.
_FALLBACKS = {
    "\u2192": "->",
    "\u2190": "<-",
    "\u2194": "<->",
    "\u21d2": "=>",
    "\u2265": ">=",
    "\u2264": "<=",
    "\u2260": "!=",
    "\u2248": "~",
    "\u2212": "-",
    "\u2010": "-",
    "\u2011": "-",
    "\u2012": "-",
    "\u2015": "-",
    "\u2043": "-",
    "\u25cf": "\u2022",
    "\u25aa": "\u2022",
    "\u25e6": "\u2022",
    "\u2023": "\u2022",
    "\u2219": "\u2022",
    "\u00a0": " ",
    "\u2002": " ",
    "\u2003": " ",
    "\u2009": " ",
    "\u200a": " ",
    "\u202f": " ",
    "\u2007": " ",
    "\u2032": "'",
    "\u2033": '"',
    "\u2713": "",
    "\u2714": "",
    "\u200b": "",
    "\u200c": "",
    "\u200d": "",
    "\ufeff": "",
    "\u2060": "",
}


def printable(text: str) -> str:
    """The text in characters the standard PDF fonts can show (WinAnsi).

    Line breaks and tabs become spaces. A character outside WinAnsi is replaced
    by a close equivalent, by its unaccented letter, or dropped, so it can never
    turn into an invisible or garbled glyph.
    """
    out: list[str] = []
    for char in re.sub(r"[\r\n\t\f\v]+", " ", text):
        if win_ansi_code(char) is not None:
            out.append(char)
            continue
        if char in _FALLBACKS:
            out.append(_FALLBACKS[char])
            continue
        folded = "".join(part for part in unicodedata.normalize("NFKD", char) if not unicodedata.combining(part))
        if folded and all(win_ansi_code(part) is not None for part in folded):
            out.append(folded)
        elif unicodedata.category(char).startswith(("Z",)):
            out.append(" ")
        elif not unicodedata.category(char).startswith(("C", "M")):
            out.append("?")
    return "".join(out)


@dataclass(frozen=True)
class Style:
    font: str
    size: float
    color: str
    line_height: float  # in points
    letter_spacing: float = 0.0

    @property
    def metrics(self) -> FontMetrics:
        return font(self.font)

    @property
    def ascent(self) -> float:
        # react-pdf gives every standard font an ascent of 900 units ("based on empirical observation").
        return 0.9 * self.size


@dataclass(frozen=True)
class Span:
    text: str
    style: Style


@dataclass
class Glyph:
    char: str
    style: Style
    advance: float  # natural advance in points: width + kerning to the next glyph + letter spacing
    extra: float = 0.0  # added by justification

    @property
    def space(self) -> bool:
        return self.char == " "


@dataclass
class Line:
    glyphs: list[Glyph]
    x: float  # where the first glyph starts, relative to the paragraph's left edge
    height: float
    ascent: float

    @property
    def x_advance(self) -> float:
        return sum(glyph.advance + glyph.extra for glyph in self.glyphs)

    @property
    def text(self) -> str:
        return "".join(glyph.char for glyph in self.glyphs)


@dataclass
class _Node:
    kind: str  # box | glue | penalty
    width: float
    start: int = 0
    end: int = 0
    stretch: float = 0.0
    shrink: float = 0.0
    penalty: float = 0.0
    flagged: int = 0


@dataclass
class _Break:
    position: int
    demerits: float
    line: int
    fitness: int
    totals: tuple[float, float, float]
    previous: _Break | None = field(default=None, repr=False)


# ---------------------------------------------------------------------------
# Knuth & Plass (textkit's port of Bram Stein's implementation)
# ---------------------------------------------------------------------------


def _cost(nodes: list[_Node], widths: list[float], total: list[float], end: int, active: _Break, line: int) -> float:
    width = total[0] - active.totals[0]
    length = widths[line - 1] if line < len(widths) else widths[-1]
    if nodes[end].kind == "penalty":
        width += nodes[end].width
    if width < length:
        stretch = total[1] - active.totals[1]
        return (length - width) / stretch if stretch > 0 else INFINITY
    if width > length:
        shrink = total[2] - active.totals[2]
        return (length - width) / shrink if shrink > 0 else INFINITY
    return 0.0


def _sum_after(nodes: list[_Node], total: list[float], index: int) -> tuple[float, float, float]:
    width, stretch, shrink = total
    for i in range(index, len(nodes)):
        node = nodes[i]
        if node.kind == "glue":
            width += node.width
            stretch += node.stretch
            shrink += node.shrink
        elif node.kind == "box" or (node.kind == "penalty" and node.penalty == -INFINITY and i > index):
            break
    return (width, stretch, shrink)


def _knuth_plass(nodes: list[_Node], widths: list[float], tolerance: float) -> list[int]:
    demerits_line, demerits_flagged, demerits_fitness = 10.0, 100.0, 3000.0
    active: list[_Break] = [_Break(0, 0.0, 0, 0, (0.0, 0.0, 0.0))]
    total = [0.0, 0.0, 0.0]

    def main_loop(node: _Node, index: int) -> None:
        nonlocal active
        position = 0
        while position < len(active):
            candidates: list[tuple[float, _Break | None]] = [(math.inf, None)] * 4
            current_line = 0
            while position < len(active):
                item = active[position]
                current_line = item.line + 1
                ratio = _cost(nodes, widths, total, index, item, current_line)
                removed = False
                if ratio < -1 or (node.kind == "penalty" and node.penalty == -INFINITY):
                    active.pop(position)
                    removed = True
                if -1 <= ratio <= tolerance:
                    badness = 100 * abs(ratio) ** 3
                    demerits = (demerits_line + badness) ** 2
                    if node.kind == "penalty" and node.penalty >= 0:
                        demerits += node.penalty**2
                    elif node.kind == "penalty" and node.penalty != -INFINITY:
                        demerits -= node.penalty**2
                    if node.kind == "penalty" and nodes[item.position].kind == "penalty":
                        demerits += demerits_flagged * node.flagged * nodes[item.position].flagged
                    if ratio < -0.5:
                        fitness = 0
                    elif ratio <= 0.5:
                        fitness = 1
                    elif ratio <= 1:
                        fitness = 2
                    else:
                        fitness = 3
                    if abs(fitness - item.fitness) > 1:
                        demerits += demerits_fitness
                    demerits += item.demerits
                    if demerits < candidates[fitness][0]:
                        candidates[fitness] = (demerits, item)
                if not removed:
                    position += 1
                if position < len(active) and active[position].line >= current_line and current_line < len(widths):
                    break
            after = _sum_after(nodes, total, index)
            for fitness, (demerits, candidate) in enumerate(candidates):
                if candidate is None:
                    continue
                new = _Break(index, demerits, candidate.line + 1, fitness, after, candidate)
                active.insert(position, new)
                position += 1

    for index, node in enumerate(nodes):
        if node.kind == "box":
            total[0] += node.width
        elif node.kind == "glue":
            if index > 0 and nodes[index - 1].kind == "box":
                main_loop(node, index)
            total[0] += node.width
            total[1] += node.stretch
            total[2] += node.shrink
        elif node.kind == "penalty" and node.penalty != INFINITY:
            main_loop(node, index)

    if not active:
        return []
    best = min(active, key=lambda item: item.demerits)  # the first of equals, as textkit picks
    for item in active:
        if item.demerits < best.demerits:
            best = item
    breaks: list[int] = []
    cursor: _Break | None = best
    while cursor is not None:
        breaks.append(cursor.position)
        cursor = cursor.previous
    return breaks[::-1]


def _best_fit(nodes: list[_Node], widths: list[float]) -> list[int]:
    """textkit's fallback when no set of breaks meets the tolerance."""

    def next_break(sub: list[_Node], line_number: int) -> int | None:
        position: int | None = None
        minimum = math.inf
        width = stretch = shrink = 0.0
        length = widths[min(line_number, len(widths) - 1)]

        def ratio_of(node: _Node) -> float:
            if width < length:
                if not node.stretch:
                    return INFINITY
                return (length - width) / stretch if stretch - node.stretch > 0 else INFINITY
            if width > length:
                if not node.shrink:
                    return INFINITY
                return (length - width) / shrink if shrink - node.shrink > 0 else INFINITY
            return 0.0

        hyphen = 0.0
        for i, node in enumerate(sub):
            if node.kind == "box":
                width += node.width
            if node.kind == "glue":
                width += node.width
                stretch += node.stretch
                shrink += node.shrink
            j = i + 1
            while j < len(sub) and sub[j].kind in ("glue", "penalty"):
                j += 1
            end_of_line = sub[j - 1]
            hyphen = end_of_line.width if end_of_line.kind == "penalty" else 0.0
            if width - shrink + hyphen > length:
                if position is None:
                    k = i + 1 if i == 0 else i
                    while k < len(sub) and sub[k].kind in ("glue", "penalty"):
                        k += 1
                    position = k - 1
                break
            if node.kind in ("penalty", "glue"):
                ratio = ratio_of(node)
                penalty = node.penalty if node.kind == "penalty" else 0.0
                badness = 100 * abs(ratio) ** 3 + penalty
                if minimum >= badness:
                    position = i
                    minimum = badness
        return position if width - shrink + hyphen > length else None

    count = 0
    line_number = 0
    sub = nodes
    breaks = [0]
    while sub:
        point = next_break(sub, line_number)
        if point is not None:
            count += point
            breaks.append(count)
            sub = sub[point + 1 :]
            count += 1
            line_number += 1
        else:
            sub = []
    return breaks


# ---------------------------------------------------------------------------
# Justification (textkit's port of Apple's algorithm)
# ---------------------------------------------------------------------------

_GROW = {"space": (0.5, 0.5, 1), "char": (0.14453125, 0.14453125, 2)}
# (react-pdf lets spaces shrink by up to a whole point: its layout passes shrinkWhitespaceFactor -0.5.)
_SHRINK = {"space": (-0.5, -0.5, 1), "char": (-0.04296875, -0.04296875, 2)}


def _justify(glyphs: list[Glyph], gap: float, runs: list[list[Glyph]]) -> None:
    table = _GROW if gap > 0 else _SHRINK
    factors: list[list[float]] = []  # [before, after, priority]
    for run in runs:
        start = len(factors)
        for index, glyph in enumerate(run):
            if glyph.space:
                before, after, priority = table["space"]
                factor = [before, after, priority]
                if index == len(run) - 1:
                    factor[0] = 0.0
                    if index > 0:
                        factors[start + index - 1][1] = 0.0
            else:
                before, after, priority = table["char"]
                factor = [before, after, priority]
            factors.append(factor)
    if not factors:
        return
    factors[0][0] = 0.0
    factors[-1][1] = 0.0

    priorities = [0.0, 0.0, 0.0, 0.0]
    total = 0.0
    for before, after, kind in factors:
        total += before + after
        priorities[int(kind)] += before + after
    highest: int = -1
    highest_sum, remaining = 0.0, gap
    priority = 0
    for priority in range(4):
        sum_ = priorities[priority]
        if sum_ != 0:
            if highest == -1:
                highest = priority
                highest_sum = sum_
            if abs(remaining) <= abs(sum_):
                priorities[priority] = remaining / sum_
                remaining = 0.0
                break
            priorities[priority] = 1.0
            remaining -= sum_
    for later in range(priority + 1, 4):
        priorities[later] = 0.0
    if remaining > 0 and highest > -1:
        priorities[highest] = (highest_sum + (gap - total)) / highest_sum
    for index, (_before, after, priority_) in enumerate(factors):
        distance = after * priorities[int(priority_)]
        if index + 1 < len(factors):
            following = factors[index + 1]
            distance += following[0] * priorities[int(following[2])]
        glyphs[index].extra = distance


# ---------------------------------------------------------------------------
# Paragraphs
# ---------------------------------------------------------------------------


@dataclass
class Paragraph:
    spans: list[Span]
    align: str = "left"  # left | center | right | justify

    def _glyphs(self) -> tuple[list[Glyph], list[tuple[int, int]]]:
        glyphs: list[Glyph] = []
        runs: list[tuple[int, int]] = []
        for span in self.spans:
            text = printable(span.text)
            if not text:
                continue
            style = span.style
            scale = style.size / 1000
            start = len(glyphs)
            for char, advance in zip(text, style.metrics.advances(text), strict=True):
                glyphs.append(Glyph(char, style, advance * scale + style.letter_spacing))
            runs.append((start, len(glyphs)))
        return glyphs, runs

    def layout(self, width: float) -> list[Line]:
        glyphs, runs = self._glyphs()
        if not glyphs:
            return []

        # Syllables: each run split on spaces, words kept whole.
        syllables: list[tuple[int, int, str]] = []
        for start, end in runs:
            text = "".join(glyph.char for glyph in glyphs[start:end])
            offset = start
            for token in (part for part in re.split(r"( +)", text) if part):
                syllables.append((offset, offset + len(token), token))
                offset += len(token)

        justify = self.align == "justify"
        nodes: list[_Node] = []
        for index, (start, end, token) in enumerate(syllables):
            token_width = sum(glyph.advance for glyph in glyphs[start:end])
            if token.strip() == "":
                nodes.append(_Node("glue", token_width, start, end, token_width * 3 / 6, token_width * 3 / 9))
            else:
                following = syllables[index + 1][2] if index + 1 < len(syllables) else None
                nodes.append(_Node("box", token_width, start, end))
                if following is not None and following != " ":
                    nodes.append(_Node("penalty", HYPHEN_WIDTH, penalty=100 if justify else 600, flagged=1))
        nodes.append(_Node("glue", 0, len(glyphs), len(glyphs), INFINITY, 0))
        nodes.append(_Node("penalty", 0, penalty=-INFINITY, flagged=1))

        widths = [width]
        tolerance = 4.0
        breaks = _knuth_plass(nodes, widths, tolerance)
        while not breaks and tolerance < TOLERANCE_LIMIT:
            tolerance += TOLERANCE_STEPS
            breaks = _knuth_plass(nodes, widths, tolerance)
        if not breaks or breaks == [0]:
            breaks = _best_fit(nodes, widths)

        ranges: list[tuple[int, int]] = []
        start = 0
        for point in breaks[1:]:
            if point == len(nodes) - 1:
                continue
            node = nodes[point]
            # (textkit adds a hyphen when it breaks at a penalty; words are never split
            # here, so a break there only falls between two runs and needs none.)
            end = nodes[point - 1].end if node.kind == "penalty" else node.end
            ranges.append((start, end))
            start = end
        ranges.append((start, len(glyphs)))

        lines: list[Line] = []
        for number, (start, end) in enumerate(ranges):
            if start >= end:
                continue
            line_glyphs = glyphs[start:end]
            line_runs = [glyphs[max(a, start) : min(b, end)] for a, b in runs if a < end and b > start]
            last = number == len(ranges) - 1
            align = ("left" if self.align == "justify" else self.align) if last else self.align
            lines.append(self._finish(line_glyphs, line_runs, width, align))
        return lines

    @staticmethod
    def _finish(glyphs: list[Glyph], runs: list[list[Glyph]], width: float, align: str) -> Line:
        # Whitespace at either end of a line does not count for alignment.
        left = 0.0
        for run in runs:
            for glyph in run:
                if not glyph.space:
                    break
                left += glyph.advance
            if not all(glyph.space for glyph in run):
                break
        right = 0.0
        for run in reversed(runs):
            for glyph in reversed(run):
                if not glyph.space:
                    break
                right += glyph.advance
            if not all(glyph.space for glyph in run):
                break
        box_x = -left
        box_width = width + left + right

        line_width = sum(glyph.advance for glyph in glyphs)
        factor = {"center": 0.5, "right": 1.0}.get(align, 0.0)
        remaining = max(0.0, box_width - line_width)
        x = box_x + remaining * factor
        if align == "justify" or line_width > box_width:
            gap = box_width - line_width
            if gap != 0:
                _justify(glyphs, gap, runs)

        styles = {id(glyph.style): glyph.style for glyph in glyphs}.values()
        height = max(style.line_height for style in styles)
        height = max(height, glyphs[0].style.line_height)
        ascent = max(style.ascent for style in styles)
        return Line(glyphs, x, height, ascent)


def text_width(spans: list[Span]) -> float:
    """The natural width of a single line of text (what a flex row gives it)."""
    paragraph = Paragraph(spans)
    glyphs, _runs = paragraph._glyphs()
    return sum(glyph.advance for glyph in glyphs)
