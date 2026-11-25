# ruff: noqa: E501  (the output schema is the web text, line for line)
"""The resume format, checked on this PC (no web call).

A port of the web app's `packages/resume-schema` (`resume-payload.ts` and
`parse.ts`): the same output schema text the prompt ends with, the same
clean-up of ChatGPT's reply (code fences, a sentence before the JSON, trailing
commas, smart quotes, raw newlines in strings, a missing closing bracket), and
the same field rules. The result is the NORMALISED resume: strings trimmed,
empty optional fields dropped, unknown keys removed, keys in schema order. That
is what is stored and synced; the database checks it again.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

#: The text every generation prompt ends with (the web's RESUME_PAYLOAD_JSON_SCHEMA).
OUTPUT_SCHEMA = """{
  "contact": {
    "fullName": "string (required)",
    "headline": "string (optional, e.g. 'Senior AI Engineer')",
    "email": "string (optional, valid email)",
    "phone": "string (optional)",
    "location": "string (optional, e.g. 'Austin, TX')",
    "linkedin": "string (optional)",
    "website": "string (optional)"
  },
  "summary": ["string (required, 1-12 entries, each a complete sentence or clause)"],
  "skills": [
    { "category": "string (required)", "items": ["string (required, 1-40 entries)"] }
  ],
  "experience": [
    {
      "company": "string (required)",
      "location": "string (optional)",
      "role": "string (required)",
      "startDate": "string (required, e.g. 'Jan 2021')",
      "endDate": "string (required, e.g. 'Present')",
      "project": "string (optional)",
      "bullets": ["string (required, 1-20 entries)"]
    }
  ],
  "education": [
    {
      "institution": "string (required)",
      "degree": "string (required)",
      "field": "string (optional)",
      "location": "string (optional)",
      "startDate": "string (optional)",
      "endDate": "string (optional)"
    }
  ],
  "projects": [
    {
      "name": "string (required)",
      "description": "string (optional)",
      "technologies": ["string (optional)"],
      "bullets": ["string (optional)"]
    }
  ],
  "coverLetter": {
    "greeting": "string (optional)",
    "paragraphs": ["string (required when coverLetter is present)"],
    "closing": "string (optional)"
  },
  "applicationAnswers": [
    { "question": "string (copied exactly from the application questions, when given)", "answer": "string (for a question with options: one option copied exactly)" }
  ]
}"""

MAX_RAW_LENGTH = 400_000
_EMAIL = re.compile(r"^(?!\.)(?!.*\.\.)([A-Z0-9_'+\-.]*)[A-Z0-9_+-]@([A-Z0-9][A-Z0-9\-]*\.)+[A-Z]{2,}$", re.IGNORECASE)
_FENCE = re.compile(r"```(?:json|JSON)?\s*\n?([\s\S]*?)\n?```")


@dataclass
class ParseResult:
    ok: bool
    resume: dict[str, Any] | None = None
    repaired: bool = False
    issues: list[dict[str, str]] = field(default_factory=list)
    repair_notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """The shape the web's validate-resume used to answer with."""
        return {"ok": self.ok, "resume": self.resume, "repaired": self.repaired, "issues": self.issues}


# ---------------------------------------------------------------------------
# Clean-up of the reply
# ---------------------------------------------------------------------------


def strip_model_formatting(raw: str) -> str:
    text = raw.removeprefix("﻿").strip()
    fence = _FENCE.search(text)
    if fence and fence.group(1):
        text = fence.group(1).strip()
    first, last = text.find("{"), text.rfind("}")
    if first > -1 and last > first:
        text = text[first : last + 1]
    return text.strip()


def _loads(text: str) -> Any:
    def refuse(constant: str) -> Any:
        raise ValueError(f"Unexpected token {constant}")

    return json.loads(text, parse_constant=refuse)


def _parses(text: str) -> bool:
    try:
        _loads(text)
    except ValueError:
        return False
    return True


def _escape_newlines_inside_strings(text: str) -> str:
    out: list[str] = []
    in_string = escape_next = False
    for char in text:
        if escape_next:
            out.append(char)
            escape_next = False
        elif char == "\\":
            out.append(char)
            escape_next = True
        elif char == '"':
            in_string = not in_string
            out.append(char)
        elif in_string and char in "\n\r":
            out.append("\\n" if char == "\n" else "\\r")
        elif in_string and char == "\t":
            out.append("\\t")
        else:
            out.append(char)
    return "".join(out)


def _close_unbalanced_containers(text: str) -> str:
    stack: list[str] = []
    in_string = escape_next = False
    for char in text:
        if escape_next:
            escape_next = False
            continue
        if char == "\\":
            escape_next = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char in "{[":
            stack.append(char)
        if char in "}]" and stack:
            stack.pop()
    if not stack:
        return text
    out = re.sub(r",\s*$", "", text)
    if in_string:
        out += '"'
    while stack:
        out += "}" if stack.pop() == "{" else "]"
    return out


def repair_json_text(raw: str) -> tuple[str, list[str]]:
    notes: list[str] = []
    text = raw
    without_commas = re.sub(r",(\s*[}\]])", r"\1", text)
    if without_commas != text:
        notes.append("Removed trailing commas.")
        text = without_commas
    straight = text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    if straight != text:
        notes.append("Normalised smart quotes.")
        text = straight
    if not _parses(text):
        escaped = _escape_newlines_inside_strings(text)
        if escaped != text:
            notes.append("Escaped raw newlines found inside string values.")
            text = escaped
    if not _parses(text):
        closed = _close_unbalanced_containers(text)
        if closed != text:
            notes.append("Closed unbalanced brackets at end of document.")
            text = closed
    return text, notes


# ---------------------------------------------------------------------------
# The field rules (resumePayloadSchema)
# ---------------------------------------------------------------------------


class _Issues:
    def __init__(self) -> None:
        self.items: list[dict[str, str]] = []

    def add(self, path: list[str | int], message: str, code: str = "custom") -> None:
        self.items.append({"path": ".".join(str(p) for p in path) or "(root)", "message": message, "code": code})


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "string"


def _required_text(obj: dict[str, Any], key: str, max_len: int, label: str, path: list[Any], issues: _Issues) -> Any:
    if key not in obj:
        issues.add([*path, key], "Required", "invalid_type")
        return None
    value = obj[key]
    if not isinstance(value, str):
        issues.add([*path, key], f"Expected string, received {_type_name(value)}", "invalid_type")
        return None
    text = value.strip()
    if not text:
        issues.add([*path, key], f"{label} must not be empty", "too_small")
    elif len(text) > max_len:
        issues.add([*path, key], f"{label} must be {max_len} characters or fewer", "too_big")
    return text


def _optional_text(obj: dict[str, Any], key: str, max_len: int, path: list[Any], issues: _Issues) -> Any:
    if key not in obj:
        return None
    value = obj[key]
    if not isinstance(value, str):
        issues.add([*path, key], f"Expected string, received {_type_name(value)}", "invalid_type")
        return None
    text = value.strip()
    if len(text) > max_len:
        issues.add([*path, key], f"String must contain at most {max_len} character(s)", "too_big")
    return text or None


def _date(obj: dict[str, Any], key: str, required: bool, path: list[Any], issues: _Issues) -> Any:
    if key not in obj:
        if required:
            issues.add([*path, key], "Required", "invalid_type")
        return None
    value = obj[key]
    if not isinstance(value, str):
        issues.add([*path, key], f"Expected string, received {_type_name(value)}", "invalid_type")
        return None
    text = value.strip()
    if not text:
        issues.add([*path, key], "Date must not be empty", "too_small")
    elif len(text) > 40:
        issues.add([*path, key], "Date must be 40 characters or fewer", "too_big")
    return text


def _text_list(
    obj: dict[str, Any],
    key: str,
    *,
    min_items: int,
    max_items: int,
    item_max: int,
    label: str,
    min_message: str,
    max_message: str,
    required: bool,
    path: list[Any],
    issues: _Issues,
) -> Any:
    if key not in obj:
        if required:
            issues.add([*path, key], "Required", "invalid_type")
        return None
    value = obj[key]
    if not isinstance(value, list):
        issues.add([*path, key], f"Expected array, received {_type_name(value)}", "invalid_type")
        return None
    out = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            issues.add([*path, key, index], f"Expected string, received {_type_name(item)}", "invalid_type")
            continue
        text = item.strip()
        if not text:
            issues.add([*path, key, index], f"{label} must not be empty", "too_small")
        elif len(text) > item_max:
            issues.add([*path, key, index], f"{label} must be {item_max} characters or fewer", "too_big")
        out.append(text)
    if len(value) < min_items:
        issues.add([*path, key], min_message, "too_small")
    if len(value) > max_items:
        issues.add([*path, key], max_message, "too_big")
    return out


def _object(value: Any, path: list[Any], issues: _Issues) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        issues.add(
            path, f"Expected object, received {_type_name(value)}" if path else "Expected object", "invalid_type"
        )
        return None
    return value


def _put(out: dict[str, Any], key: str, value: Any) -> None:
    if value is not None:
        out[key] = value


def _contact(value: Any, issues: _Issues) -> dict[str, Any]:
    path: list[Any] = ["contact"]
    obj = _object(value, path, issues) if value is not None else None
    if value is None:
        issues.add(path, "Required", "invalid_type")
    out: dict[str, Any] = {}
    if obj is None:
        return out
    _put(out, "fullName", _required_text(obj, "fullName", 120, "Full name", path, issues))
    _put(out, "headline", _optional_text(obj, "headline", 160, path, issues))
    if "email" in obj:
        raw = obj["email"]
        if not isinstance(raw, str):
            issues.add([*path, "email"], f"Expected string, received {_type_name(raw)}", "invalid_type")
        elif raw != "":
            text = raw.strip()
            if not _EMAIL.match(text):
                issues.add([*path, "email"], "Contact email must be a valid email address", "invalid_string")
            elif len(text) > 254:
                issues.add([*path, "email"], "String must contain at most 254 character(s)", "too_big")
            else:
                out["email"] = text
    for key, max_len in (("phone", 40), ("location", 120), ("linkedin", 300), ("website", 300)):
        _put(out, key, _optional_text(obj, key, max_len, path, issues))
    return out


def _list_of_objects(
    root: dict[str, Any],
    key: str,
    *,
    min_items: int,
    max_items: int,
    required: bool,
    min_message: str,
    max_message: str,
    issues: _Issues,
) -> list[tuple[int, dict[str, Any]]] | None:
    if key not in root:
        if required:
            issues.add([key], "Required", "invalid_type")
        return None
    value = root[key]
    if not isinstance(value, list):
        issues.add([key], f"Expected array, received {_type_name(value)}", "invalid_type")
        return None
    if len(value) < min_items:
        issues.add([key], min_message, "too_small")
    if len(value) > max_items:
        issues.add([key], max_message, "too_big")
    items = []
    for index, item in enumerate(value):
        obj = _object(item, [key, index], issues)
        if obj is not None:
            items.append((index, obj))
    return items


def validate_resume(data: Any) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    """Check a parsed resume. Returns (normalised resume, []) or (None, issues)."""
    issues = _Issues()
    root = _object(data, [], issues)
    if root is None:
        return None, issues.items
    out: dict[str, Any] = {"contact": _contact(root.get("contact"), issues) if "contact" in root else {}}
    if "contact" not in root:
        issues.add(["contact"], "Required", "invalid_type")

    summary = _text_list(
        root,
        "summary",
        min_items=1,
        max_items=12,
        item_max=1200,
        label="Summary line",
        min_message="Summary needs at least one line",
        max_message="Summary may not exceed 12 lines",
        required=True,
        path=[],
        issues=issues,
    )
    _put(out, "summary", summary)

    skills = _list_of_objects(
        root,
        "skills",
        min_items=1,
        max_items=15,
        required=True,
        min_message="At least one skill category is required",
        max_message="No more than 15 skill categories",
        issues=issues,
    )
    if skills is not None:
        rows = []
        for index, obj in skills:
            path: list[Any] = ["skills", index]
            row: dict[str, Any] = {}
            _put(row, "category", _required_text(obj, "category", 80, "Skill category", path, issues))
            _put(
                row,
                "items",
                _text_list(
                    obj,
                    "items",
                    min_items=1,
                    max_items=40,
                    item_max=80,
                    label="Skill",
                    min_message="Each skill category needs at least one skill",
                    max_message="A skill category may not contain more than 40 skills",
                    required=True,
                    path=path,
                    issues=issues,
                ),
            )
            rows.append(row)
        out["skills"] = rows

    experience = _list_of_objects(
        root,
        "experience",
        min_items=1,
        max_items=25,
        required=True,
        min_message="At least one experience entry is required",
        max_message="No more than 25 experience entries",
        issues=issues,
    )
    if experience is not None:
        rows = []
        for index, obj in experience:
            path = ["experience", index]
            row = {}
            _put(row, "company", _required_text(obj, "company", 120, "Company", path, issues))
            _put(row, "location", _optional_text(obj, "location", 120, path, issues))
            _put(row, "role", _required_text(obj, "role", 140, "Role", path, issues))
            _put(row, "startDate", _date(obj, "startDate", True, path, issues))
            _put(row, "endDate", _date(obj, "endDate", True, path, issues))
            _put(row, "project", _optional_text(obj, "project", 200, path, issues))
            _put(
                row,
                "bullets",
                _text_list(
                    obj,
                    "bullets",
                    min_items=1,
                    max_items=20,
                    item_max=600,
                    label="Experience bullet",
                    min_message="Each experience entry needs at least one bullet",
                    max_message="An experience entry may not contain more than 20 bullets",
                    required=True,
                    path=path,
                    issues=issues,
                ),
            )
            rows.append(row)
        out["experience"] = rows

    education = _list_of_objects(
        root,
        "education",
        min_items=0,
        max_items=15,
        required=False,
        min_message="",
        max_message="Array must contain at most 15 element(s)",
        issues=issues,
    )
    if education is not None:
        rows = []
        for index, obj in education:
            path = ["education", index]
            row = {}
            _put(row, "institution", _required_text(obj, "institution", 160, "Institution", path, issues))
            _put(row, "degree", _required_text(obj, "degree", 160, "Degree", path, issues))
            _put(row, "field", _optional_text(obj, "field", 160, path, issues))
            _put(row, "location", _optional_text(obj, "location", 120, path, issues))
            _put(row, "startDate", _date(obj, "startDate", False, path, issues))
            _put(row, "endDate", _date(obj, "endDate", False, path, issues))
            rows.append(row)
        out["education"] = rows

    projects = _list_of_objects(
        root,
        "projects",
        min_items=0,
        max_items=25,
        required=False,
        min_message="",
        max_message="Array must contain at most 25 element(s)",
        issues=issues,
    )
    if projects is not None:
        rows = []
        for index, obj in projects:
            path = ["projects", index]
            row = {}
            _put(row, "name", _required_text(obj, "name", 140, "Project name", path, issues))
            _put(row, "description", _optional_text(obj, "description", 600, path, issues))
            _put(
                row,
                "technologies",
                _text_list(
                    obj,
                    "technologies",
                    min_items=0,
                    max_items=40,
                    item_max=60,
                    label="Technology",
                    min_message="",
                    max_message="Array must contain at most 40 element(s)",
                    required=False,
                    path=path,
                    issues=issues,
                ),
            )
            _put(
                row,
                "bullets",
                _text_list(
                    obj,
                    "bullets",
                    min_items=0,
                    max_items=20,
                    item_max=600,
                    label="Project bullet",
                    min_message="",
                    max_message="Array must contain at most 20 element(s)",
                    required=False,
                    path=path,
                    issues=issues,
                ),
            )
            rows.append(row)
        out["projects"] = rows

    if "coverLetter" in root:
        letter = _object(root["coverLetter"], ["coverLetter"], issues)
        if letter is not None:
            path = ["coverLetter"]
            row = {}
            _put(row, "greeting", _optional_text(letter, "greeting", 200, path, issues))
            _put(
                row,
                "paragraphs",
                _text_list(
                    letter,
                    "paragraphs",
                    min_items=1,
                    max_items=12,
                    item_max=3000,
                    label="Cover letter paragraph",
                    min_message="A cover letter needs at least one paragraph",
                    max_message="A cover letter may not exceed 12 paragraphs",
                    required=True,
                    path=path,
                    issues=issues,
                ),
            )
            _put(row, "closing", _optional_text(letter, "closing", 300, path, issues))
            out["coverLetter"] = row

    # Answers to the job site's own questions: kept when usable, never a reason to reject the resume.
    answers = root.get("applicationAnswers")
    if isinstance(answers, list):
        rows_out: list[dict[str, str]] = []
        for item in answers[:80]:
            if not isinstance(item, dict):
                continue
            question = " ".join(str(item.get("question") or "").split())[:1000]
            answer = item.get("answer")
            if isinstance(answer, list):
                answer = "; ".join(str(part) for part in answer if str(part).strip())
            answer_text = str(answer if answer is not None else "").strip()[:5000]
            if question and answer_text:
                rows_out.append({"question": question, "answer": answer_text})
        if rows_out:
            out["applicationAnswers"] = rows_out

    if issues.items:
        return None, issues.items
    return out, []


def _try(text: str) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    try:
        data = _loads(text)
    except ValueError as error:
        return None, [{"path": "(root)", "message": f"Response was not valid JSON: {error}", "code": "invalid_json"}]
    return validate_resume(data)


def parse_resume_payload(raw: str) -> ParseResult:
    """Parse ChatGPT's reply into a checked, normalised resume (one repair attempt, like the web)."""
    if not isinstance(raw, str) or not raw.strip():
        return ParseResult(
            False, issues=[{"path": "(root)", "message": "Model returned an empty response.", "code": "empty"}]
        )
    if len(raw) > MAX_RAW_LENGTH:
        return ParseResult(
            False,
            issues=[
                {
                    "path": "(root)",
                    "message": f"Model response exceeded {MAX_RAW_LENGTH} characters.",
                    "code": "too_big",
                }
            ],
        )
    cleaned = strip_model_formatting(raw)
    resume, issues = _try(cleaned)
    if resume is not None:
        return ParseResult(True, resume)
    repaired_text, notes = repair_json_text(cleaned)
    resume, issues = _try(repaired_text)
    if resume is not None:
        return ParseResult(True, resume, repaired=True, repair_notes=notes)
    return ParseResult(False, repaired=True, issues=issues[:50], repair_notes=notes)
