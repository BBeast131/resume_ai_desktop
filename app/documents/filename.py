"""File names for resumes: the web app's `buildResumeFilename`, in Python.

`Full Name_Role_Company.pdf`: the three parts joined by one underscore each,
the words inside a part kept as they are. A part that is missing, or that
sanitises away to nothing, is left out together with its underscore.
"""

from __future__ import annotations

import re
import unicodedata

_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{n}" for n in range(1, 10)} | {f"LPT{n}" for n in range(1, 10)}


def sanitize_filename_part(value: str | None, max_length: int = 60) -> str:
    """One readable, safe part: letters, digits, spaces and - & . , + # ( ); accents folded."""
    if not value:
        return ""
    part = unicodedata.normalize("NFKD", value)
    part = re.sub(r"[̀-ͯ]", "", part)
    part = re.sub(r"[^A-Za-z0-9 \-&.,+#()]+", " ", part)
    part = re.sub(r"\.{2,}", ".", part)  # ".." never survives
    part = re.sub(r"\s+", " ", part).strip()
    part = part[:max_length].strip()
    part = re.sub(r"^[.\s]+|[.\s]+$", "", part)  # Windows drops trailing dots; a leading dot hides the file
    if not re.search(r"[A-Za-z0-9]", part):
        return ""
    if part.upper() in _RESERVED:
        part = f"{part} file"
    return part


def build_resume_filename(full_name: str | None, company: str | None, role: str | None, suffix: str = ".pdf") -> str:
    segments = [
        sanitize_filename_part(full_name, 60) or "Candidate",
        sanitize_filename_part(role, 60),
        sanitize_filename_part(company, 50),
    ]
    base = "_".join(segment for segment in segments if segment)[:180]
    base = re.sub(r"[_.\s]+$", "", base)
    return f"{base or 'Resume'}{suffix}"
