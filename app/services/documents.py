"""PDF and DOCX: made on this PC, with the web app's template and layout.

The files are rendered here (app/documents), so a download needs neither the
web app nor the internet. The template's settings (fonts, colours, spacing,
section order) are read from Supabase, where the web app keeps them, so a
change an admin makes on the web reaches the desktop too. The last template
read is kept on disk for offline use; with none at all, the built-in defaults
(the web app's defaults) are used.

The last rendered file per record is kept, so opening it again is instant.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.automation.resume_payload import validate_resume
from app.config import user_data_dir
from app.documents import (
    CACHE_NAMES,
    RENDERER_VERSION,
    Format,
    TemplateConfig,
    has_cover_letter,
    parse_template_config,
    render_document,
)
from app.documents.template import DEFAULT_TEMPLATE

log = logging.getLogger(__name__)

__all__ = ["DocumentError", "DocumentService", "Format", "RenderedDocument", "save_copy"]

#: How long a template read from Supabase is used before it is read again.
TEMPLATE_FRESH_SECONDS = 15 * 60

TemplateSource = Callable[[], Awaitable[dict[str, Any] | None]]


class DocumentError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class RenderedDocument:
    #: The cached file. Its name is short and fixed (Windows paths are limited to 260 characters).
    path: Path
    #: The real name: `Full Name_Role_Company.pdf`.
    filename: str


def _fingerprint(resume_json: str, company: str, role: str, config: TemplateConfig) -> str:
    digest = hashlib.sha256()
    template = json.dumps(asdict(config), sort_keys=True, default=str)
    for part in (RENDERER_VERSION, resume_json, company, role, template):
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()[:16]


class DocumentService:
    def __init__(self, user_id: str, template_source: TemplateSource | None = None) -> None:
        self.cache_dir = user_data_dir(user_id) / "documents"
        self.template_source = template_source
        self._template: TemplateConfig | None = None
        self._template_read_at = 0.0
        self._template_lock = asyncio.Lock()

    # -- the template ---------------------------------------------------------------------

    @property
    def _template_file(self) -> Path:
        return self.cache_dir / "template.json"

    def _stored_template(self) -> TemplateConfig | None:
        try:
            return parse_template_config(json.loads(self._template_file.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None

    async def template(self) -> TemplateConfig:
        """The active template: from Supabase when due, else the last one read, else the defaults."""
        async with self._template_lock:
            fresh = time.monotonic() - self._template_read_at < TEMPLATE_FRESH_SECONDS
            if self._template is not None and fresh:
                return self._template
            raw: dict[str, Any] | None = None
            if self.template_source is not None:
                try:
                    raw = await self.template_source()
                except Exception as error:  # offline, signed out, Supabase down: use what we have
                    log.info("documents.template_unavailable kind=%s", type(error).__name__)
            if raw is not None:
                self._template = parse_template_config(raw)
                self._template_read_at = time.monotonic()
                try:
                    self.cache_dir.mkdir(parents=True, exist_ok=True)
                    self._template_file.write_text(json.dumps(raw), encoding="utf-8")
                except OSError:
                    pass
            elif self._template is None:
                self._template = self._stored_template() or DEFAULT_TEMPLATE
            return self._template

    # -- files ----------------------------------------------------------------------------

    def _folder(self, record_id: str) -> Path:
        safe = "".join(ch for ch in record_id if ch.isalnum() or ch == "-") or "record"
        return self.cache_dir / safe

    def _entry(self, record_id: str, fmt: Format) -> dict[str, Any] | None:
        folder = self._folder(record_id)
        try:
            entry = json.loads((folder / f"{fmt}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(entry, dict) or not (folder / CACHE_NAMES[fmt]).is_file():
            return None
        return entry

    def cached(self, record_id: str, fmt: Format, fingerprint: str | None = None) -> RenderedDocument | None:
        """The last rendered file for this record, if there is one (and, when asked, if it is current)."""
        entry = self._entry(record_id, fmt)
        if entry is None:
            return None
        if fingerprint is not None and entry.get("fingerprint") != fingerprint:
            return None
        return RenderedDocument(
            self._folder(record_id) / CACHE_NAMES[fmt], str(entry.get("filename") or CACHE_NAMES[fmt])
        )

    async def get(self, *, record_id: str, resume_json: str, company: str, role: str, fmt: Format) -> RenderedDocument:
        """The document for a record: the cached file while it is current, otherwise rendered now."""
        config = await self.template()
        fingerprint = _fingerprint(resume_json, company, role, config)
        current = self.cached(record_id, fmt, fingerprint)
        if current is not None:
            return current

        try:
            data: Any = json.loads(resume_json)
        except ValueError as error:
            raise DocumentError("This record's resume JSON is damaged and cannot be rendered.") from error
        resume, issues = validate_resume(data)
        if resume is None:
            first = issues[0] if issues else {}
            where = f" ({first.get('path')})" if first.get("path") else ""
            raise DocumentError(
                f"This record's resume JSON is not in the resume format{where}: {first.get('message') or 'invalid'}."
            )
        if fmt == "letter" and not has_cover_letter(resume):
            raise DocumentError("This resume was generated without a cover letter.")

        started = time.monotonic()
        try:
            content, filename = await asyncio.to_thread(render_document, resume, config, company, role, fmt)
        except Exception as error:
            # Counts only: no resume text reaches the log.
            log.error("documents.render_failed format=%s kind=%s", fmt, type(error).__name__)
            raise DocumentError(
                "The Word document could not be made." if fmt == "docx" else "The PDF could not be made."
            ) from error
        log.info(
            "documents.rendered format=%s bytes=%s ms=%s", fmt, len(content), int((time.monotonic() - started) * 1000)
        )

        folder = self._folder(record_id)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / CACHE_NAMES[fmt]
            path.write_bytes(content)
            (folder / f"{fmt}.json").write_text(
                json.dumps({"filename": filename, "fingerprint": fingerprint, "rendered_at": time.time()}),
                encoding="utf-8",
            )
        except OSError as error:
            raise DocumentError("The document could not be stored in the app's data folder.") from error
        return RenderedDocument(path, filename)


def save_copy(document: RenderedDocument, folder: Path) -> Path:
    """Copy a rendered file into the Downloads folder under its real name, never overwriting another file."""
    folder.mkdir(parents=True, exist_ok=True)
    name = Path(document.filename)
    target = folder / name.name
    content = document.path.read_bytes()
    counter = 1
    while target.exists():
        if target.read_bytes() == content:
            return target  # the very same file is already there
        counter += 1
        target = folder / f"{name.stem} ({counter}){name.suffix}"
    shutil.copyfile(document.path, target)
    return target
