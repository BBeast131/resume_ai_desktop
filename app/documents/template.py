"""The resume template: the web app's `resumeTemplateConfigSchema`, in Python.

The template is a row in Supabase (`resume_templates`, the active one). Every
signed-in user may read it, so the desktop renders with exactly the settings
the web app uses. A missing field takes its default; a row with any invalid
value falls back to the defaults altogether, as the web app's
`parseTemplateConfig` does, so one bad admin edit can never stop rendering.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, fields, replace
from typing import Any

SECTIONS = ("summary", "skills", "experience", "projects", "education")
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


@dataclass(frozen=True)
class Labels:
    summary: str = "Summary"
    skills: str = "Core Skills"
    experience: str = "Professional Experience"
    projects: str = "Projects"
    education: str = "Education"


@dataclass(frozen=True)
class TemplateConfig:
    page_size: str = "LETTER"
    font_family: str = "Helvetica"
    font_size: float = 9
    section_title_size: float = 10.5
    name_size: float = 22
    headline_size: float = 14
    margin_top: float = 30
    margin_bottom: float = 30
    margin_horizontal: float = 30
    line_height: float = 1.38
    section_spacing: float = 13
    bullet_spacing: float = 3.5
    entry_spacing: float = 9
    header_alignment: str = "center"
    section_title_style: str = "uppercase"
    section_title_rule: bool = True
    bullet_character: str = "•"
    accent_color: str = "#155EEF"
    text_color: str = "#101828"
    secondary_color: str = "#1849A9"
    rule_color: str = "#B2CCFF"
    divider_color: str = "#E4E7EC"
    summary_background: str = "#F4F8FF"
    justify_text: bool = True
    skill_label_width: float = 128
    entry_dividers: bool = True
    header_divider: bool = True
    show_headline: bool = True
    section_order: tuple[str, ...] = SECTIONS
    labels: Labels = field(default_factory=Labels)

    @property
    def bold_font(self) -> str:
        return "Times-Bold" if self.font_family == "Times-Roman" else f"{self.font_family}-Bold"

    @property
    def italic_font(self) -> str:
        return "Times-Italic" if self.font_family == "Times-Roman" else f"{self.font_family}-Oblique"


DEFAULT_TEMPLATE = TemplateConfig()


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


_NUMBERS: dict[str, tuple[float, float]] = {
    "font_size": (7, 14),
    "section_title_size": (8, 20),
    "name_size": (12, 32),
    "headline_size": (8, 18),
    "margin_top": (12, 96),
    "margin_bottom": (12, 96),
    "margin_horizontal": (12, 96),
    "line_height": (1, 2),
    "section_spacing": (0, 40),
    "bullet_spacing": (0, 20),
    "entry_spacing": (0, 30),
    "skill_label_width": (60, 220),
}
_CHOICES: dict[str, tuple[str, ...]] = {
    "page_size": ("LETTER", "A4"),
    "font_family": ("Helvetica", "Times-Roman", "Courier"),
    "header_alignment": ("left", "center"),
    "section_title_style": ("uppercase", "capitalize", "none"),
    "bullet_character": ("•", "-", "–", "*"),
}
_COLOURS = ("accent_color", "text_color", "secondary_color", "rule_color", "divider_color", "summary_background")
_FLAGS = ("section_title_rule", "justify_text", "entry_dividers", "header_divider", "show_headline")


class _InvalidError(Exception):
    pass


def _value(name: str, raw: Any) -> Any:
    if name in _NUMBERS:
        low, high = _NUMBERS[name]
        if isinstance(raw, bool) or not isinstance(raw, int | float) or not low <= raw <= high:
            raise _InvalidError(name)
        return float(raw)
    if name in _CHOICES:
        if raw not in _CHOICES[name]:
            raise _InvalidError(name)
        return raw
    if name in _COLOURS:
        if not isinstance(raw, str) or not _HEX.match(raw):
            raise _InvalidError(name)
        return raw
    if name in _FLAGS:
        if not isinstance(raw, bool):
            raise _InvalidError(name)
        return raw
    if name == "section_order":
        if not isinstance(raw, list) or any(item not in SECTIONS for item in raw):
            raise _InvalidError(name)
        return tuple(raw)
    if name == "labels":
        if not isinstance(raw, dict):
            raise _InvalidError(name)
        values = {}
        for label in fields(Labels):
            if label.name not in raw or raw[label.name] is None:
                continue
            text = raw[label.name]
            if not isinstance(text, str) or not 1 <= len(text.strip()) <= 60:
                raise _InvalidError(name)
            values[label.name] = text.strip()
        return Labels(**values)
    raise _InvalidError(name)


def parse_template_config(value: Any) -> TemplateConfig:
    """A stored template config: defaults for missing fields, all defaults if anything is invalid."""
    if not isinstance(value, dict):
        return DEFAULT_TEMPLATE
    changes: dict[str, Any] = {}
    try:
        for item in fields(TemplateConfig):
            key = _camel(item.name)
            if key in value and value[key] is not None:
                changes[item.name] = _value(item.name, value[key])
    except _InvalidError:
        return DEFAULT_TEMPLATE
    return replace(DEFAULT_TEMPLATE, **changes)


def format_section_title(title: str, style: str) -> str:
    if style == "uppercase":
        return title.upper()
    if style == "capitalize":
        return re.sub(r"\b\w", lambda match: match.group(0).upper(), title, flags=re.ASCII)
    return title
