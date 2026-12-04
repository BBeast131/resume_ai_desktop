"""Everything the app does with the local database, in one place.

The UI and the automation never write SQL; they call these methods. Each
method is one transaction, so a crash or a Stop can never leave half a record.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import defer

from app.automation.job_rules import url_key as job_url_key
from app.data.db import Database
from app.data.models import (
    SOURCE_SITES,
    STATUSES,
    SUBMITTED_STATUSES,
    GeneratedResume,
    SavedJob,
    SkippedJob,
    StatusEvent,
    SyncState,
    UserAssets,
)
from app.data.types import from_iso, new_id, utcnow
from app.services.dedupe import job_key

#: Marks a saved job taken out because this profile may only see its own finds from the shared
#: list. The web app does not pass such a removal on to the profile's other PCs. Same text as
#: DESKTOP_SHARED_ACCESS_REMOVED in the web app's resume-schema package.
SHARED_ACCESS_REMOVED = "Not shared with this profile"

SaveOutcome = Literal["saved", "restored", "duplicate_saved", "duplicate_generated"]
DateField = Literal["created_at", "applied_at", "shortlisted_at", "rejected_at"]


@dataclass(frozen=True)
class SaveResult:
    outcome: SaveOutcome
    job: SavedJob | None

    @property
    def saved(self) -> bool:
        return self.outcome in ("saved", "restored")


@dataclass(frozen=True)
class ResumeFilter:
    """What the Generated Resumes table shows. The dashboard builds these for its drill-downs."""

    search: str = ""
    #: One status, or several (the Applied card means applied + shortlisted + rejected).
    statuses: tuple[str, ...] = ()
    newest_first: bool = True
    date_from: datetime | None = None
    date_to: datetime | None = None
    date_field: DateField = "created_at"
    include_deleted: bool = False


@dataclass(frozen=True)
class MergeResult:
    changed: int
    #: Records the server knows and this file does not, seen in a status-only pull.
    missing: tuple[str, ...] = ()
    #: Records this pull created here (made on another PC, or restored).
    created: tuple[str, ...] = ()


@dataclass(frozen=True)
class PushSnapshot:
    """A dirty row as it was when it was sent, so a later edit is not marked clean."""

    id: str
    updated_at: datetime


def apply_status(resume: GeneratedResume, status: str, at: datetime) -> bool:
    """Move a resume to `status` and stamp the milestones it implies.

    Milestones are set the first time a stage is reached and never cleared.
    Shortlisted and rejected both imply the resume was applied.
    Returns False when the status did not change.
    """
    if status not in STATUSES:
        raise ValueError(f"Unknown status: {status}")
    if resume.status == status:
        return False

    resume.status = status
    resume.status_changed_at = at
    if status in SUBMITTED_STATUSES and resume.applied_at is None:
        resume.applied_at = at
    if status == "shortlisted" and resume.shortlisted_at is None:
        resume.shortlisted_at = at
    if status == "rejected" and resume.rejected_at is None:
        resume.rejected_at = at
    resume.updated_at = at
    resume.dirty = True
    return True


def _earliest(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _parse(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return from_iso(value)
    except ValueError:
        return None


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return from_iso(value)
    except ValueError:
        return None


@dataclass
class SharedImportContext:
    """This profile's resumes and saved jobs, as keys, for one pull of the shared list."""

    generated_urls: set[str]
    generated_keys: set[str]
    saved_keys: set[str]


@dataclass(frozen=True)
class DuplicateReport:
    """What a duplicate check did."""

    #: Saved jobs looked at.
    examined: int
    #: Saved jobs taken out of the list.
    removed: int
    #: ...of which a resume had already been generated for the job.
    already_generated: int
    #: ...of which an older saved job was the same job.
    same_as_saved: int


class Store:
    def __init__(self, database: Database) -> None:
        self.database = database

    # ------------------------------------------------------------------
    # Saved jobs
    # ------------------------------------------------------------------

    def add_saved_job(
        self,
        *,
        url: str,
        url_key: str,
        source_site: str,
        role: str | None,
        company: str | None,
        jd_text: str | None = None,
        confidence: float | None = None,
        apply_url: str | None = None,
        now: datetime | None = None,
    ) -> SaveResult:
        """Save a job unless it is already saved or already generated."""
        at = now or utcnow()
        apply = (apply_url or "").strip()[:2048] or None
        with self.database.session() as session:
            generated = session.scalar(select(GeneratedResume.id).where(GeneratedResume.url_key == url_key).limit(1))
            if generated:
                return SaveResult("duplicate_generated", None)

            existing = session.scalar(select(SavedJob).where(SavedJob.url_key == url_key))
            if existing is not None and existing.deleted_at is None:
                return SaveResult("duplicate_saved", existing)

            if existing is not None:
                # Removed earlier and saved again: the same row comes back to the end of the queue.
                existing.deleted_at = None
                existing.url = url
                existing.apply_url = apply
                existing.source_site = source_site
                existing.role = role
                existing.company = company
                existing.jd_text = jd_text
                existing.extraction_confidence = confidence
                existing.attention_reason = None
                existing.skip_reason = None
                existing.skipped_at = None
                existing.created_at = at
                existing.updated_at = at
                existing.dirty = True
                existing.shared = False  # this profile found it itself this time
                return SaveResult("restored", existing)

            job = SavedJob(
                url=url,
                url_key=url_key,
                apply_url=apply,
                source_site=source_site,
                role=role,
                company=company,
                jd_text=jd_text,
                extraction_confidence=confidence,
                created_at=at,
                updated_at=at,
                dirty=True,
            )
            session.add(job)
            return SaveResult("saved", job)

    def saved_state(self, url_key: str) -> Literal["saved", "generated"] | None:
        """Whether a job page is already in Saved Jobs or already has a generated resume."""
        if not url_key:
            return None
        with self.database.session() as session:
            if session.scalar(select(GeneratedResume.id).where(GeneratedResume.url_key == url_key).limit(1)):
                return "generated"
            saved = session.scalar(
                select(SavedJob.id).where(SavedJob.url_key == url_key, SavedJob.deleted_at.is_(None)).limit(1)
            )
            return "saved" if saved else None

    def list_saved_jobs(
        self,
        *,
        search: str = "",
        newest_first: bool = False,
        attention_only: bool = False,
        skipped_only: bool = False,
        light: bool = False,
    ) -> list[SavedJob]:
        """The saved jobs. With `light`, the stored job description is not loaded (and must not
        be read from the returned rows): tables and the queue list only show company and role, and
        with thousands of saved jobs the descriptions are most of the data."""
        with self.database.session() as session:
            query = select(SavedJob).where(SavedJob.deleted_at.is_(None))
            if light:
                query = query.options(defer(SavedJob.jd_text))
            term = search.strip()
            if term:
                like = f"%{term}%"
                query = query.where(or_(SavedJob.company.ilike(like), SavedJob.role.ilike(like)))
            if attention_only:
                query = query.where(SavedJob.attention_reason.is_not(None))
            if skipped_only:
                query = query.where(SavedJob.skip_reason.is_not(None))
            order = SavedJob.created_at.desc() if newest_first else SavedJob.created_at.asc()
            return list(session.scalars(query.order_by(order, SavedJob.id)))

    def queue(self, *, include_attention: bool, include_skipped: bool = False, light: bool = False) -> list[SavedJob]:
        """The jobs a run will process, oldest first. Jobs set aside (needing attention) and jobs
        an earlier run skipped are left out unless asked for."""
        jobs = self.list_saved_jobs(light=light)
        return [
            job
            for job in jobs
            if (include_attention or not job.attention_reason) and (include_skipped or not job.skip_reason)
        ]

    def saved_job_count(self) -> int:
        with self.database.session() as session:
            return int(
                session.scalar(select(func.count()).select_from(SavedJob).where(SavedJob.deleted_at.is_(None))) or 0
            )

    def attention_count(self) -> int:
        with self.database.session() as session:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(SavedJob)
                    .where(SavedJob.deleted_at.is_(None), SavedJob.attention_reason.is_not(None))
                )
                or 0
            )

    def skipped_count(self) -> int:
        with self.database.session() as session:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(SavedJob)
                    .where(SavedJob.deleted_at.is_(None), SavedJob.skip_reason.is_not(None))
                )
                or 0
            )

    def get_saved_job(self, job_id: str) -> SavedJob | None:
        with self.database.session() as session:
            return session.get(SavedJob, job_id)

    def remove_saved_jobs(self, job_ids: Iterable[str], now: datetime | None = None) -> int:
        """Soft-delete these saved jobs (sync carries the removal). Bulk, in chunks, so removing
        hundreds at once stays a handful of statements. Returns how many were live."""
        at = now or utcnow()
        ids = list(dict.fromkeys(str(job_id) for job_id in job_ids))
        removed = 0
        with self.database.session() as session:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(SavedJob)
                        .where(SavedJob.id.in_(chunk), SavedJob.deleted_at.is_(None))
                        .values(deleted_at=at, updated_at=at, dirty=True)
                        .execution_options(synchronize_session=False)
                    ),
                )
                removed += result.rowcount or 0
        return removed

    def remove_duplicate_saved_jobs(self, now: datetime | None = None) -> DuplicateReport:
        """Take every duplicate out of the saved list, in one pass and one transaction.

        A saved job is a duplicate when its company and role (see `app.services.dedupe`) match

        * a resume that was already generated, or
        * an older saved job: the oldest copy stays, the later ones go.

        Built to stay quick as the list grows. It reads four short columns per saved job and
        two per resume (never a job description or a resume), walks them once with a set, and
        writes the result with a few bulk statements, so the work grows in step with the number
        of rows rather than with its square. Each removed job is written to the skipped log.
        """
        at = now or utcnow()
        with self.database.session() as session:
            seen: set[str] = set()
            for done_company, done_role in session.execute(
                select(GeneratedResume.company, GeneratedResume.role).where(GeneratedResume.deleted_at.is_(None))
            ):
                done_key = job_key(done_company, done_role)
                if done_key is not None:
                    seen.add(done_key)
            generated = frozenset(seen)

            examined = 0
            remove_ids: list[str] = []
            skips: list[dict[str, Any]] = []
            already_generated = 0
            for job_id, url, company, role in session.execute(
                select(SavedJob.id, SavedJob.url, SavedJob.company, SavedJob.role)
                .where(SavedJob.deleted_at.is_(None))
                .order_by(SavedJob.created_at, SavedJob.id)
            ):
                examined += 1
                key = job_key(company, role)
                if key is None:
                    continue
                if key not in seen:
                    seen.add(key)
                    continue
                was_generated = key in generated
                already_generated += was_generated
                remove_ids.append(job_id)
                skips.append(
                    {
                        "id": new_id(),
                        "url": url,
                        "role": role,
                        "company": company,
                        "reason": "duplicate",
                        "detail": "A resume was already generated for this job"
                        if was_generated
                        else "The same job is already in the saved list",
                        "created_at": at,
                    }
                )

            # SQLite caps the number of bound values in one statement; 500 ids is well inside it.
            for start in range(0, len(remove_ids), 500):
                chunk = remove_ids[start : start + 500]
                session.execute(
                    update(SavedJob).where(SavedJob.id.in_(chunk)).values(deleted_at=at, updated_at=at, dirty=True)
                )
                session.execute(insert(SkippedJob), skips[start : start + 500])

        return DuplicateReport(
            examined=examined,
            removed=len(remove_ids),
            already_generated=already_generated,
            same_as_saved=len(remove_ids) - already_generated,
        )

    # ------------------------------------------------------------------
    # The shared job list (every profile's finds, one copy each on the web)
    # ------------------------------------------------------------------

    def unpublished_jobs(self, *, since: datetime, limit: int) -> list[SavedJob]:
        """Jobs this profile found that are not on the shared list yet, oldest first.

        Jobs still in the list are always shared. A job that already left it (a resume was
        made, or it was removed) is shared only when it was found after `since`: a long
        history of old finds is not pushed onto everyone's list.
        """
        with self.database.session() as session:
            return list(
                session.scalars(
                    select(SavedJob)
                    .where(
                        SavedJob.published_at.is_(None),
                        or_(SavedJob.deleted_at.is_(None), SavedJob.created_at >= since),
                    )
                    .order_by(SavedJob.created_at, SavedJob.id)
                    .limit(limit)
                )
            )

    def mark_published(self, ids: Sequence[str], now: datetime | None = None) -> None:
        """Remember that these jobs are on the shared list. Not a local change: nothing to sync."""
        if not ids:
            return
        at = now or utcnow()
        with self.database.session() as session:
            session.execute(update(SavedJob).where(SavedJob.id.in_(list(ids))).values(published_at=at))

    def shared_import_context(self) -> SharedImportContext:
        """What this profile already knows, read once per pull (short columns only)."""
        with self.database.session() as session:
            generated_keys: set[str] = set()
            generated_urls: set[str] = set()
            for company, role, key in session.execute(
                select(GeneratedResume.company, GeneratedResume.role, GeneratedResume.url_key).where(
                    GeneratedResume.deleted_at.is_(None)
                )
            ):
                identity = job_key(company, role)
                if identity is not None:
                    generated_keys.add(identity)
                if key:
                    generated_urls.add(key)
            saved_keys: set[str] = set()
            for saved_company, saved_role in session.execute(
                select(SavedJob.company, SavedJob.role).where(SavedJob.deleted_at.is_(None))
            ):
                saved_identity = job_key(saved_company, saved_role)
                if saved_identity is not None:
                    saved_keys.add(saved_identity)
        return SharedImportContext(generated_urls, generated_keys, saved_keys)

    def import_shared_jobs(
        self, jobs: Sequence[dict[str, Any]], context: SharedImportContext, now: datetime | None = None
    ) -> int:
        """Add jobs from the shared list to this profile's own list. Returns how many were added.

        A job is left out when this profile already has it in any state (in the list,
        removed, or turned into a resume: removals are this profile's own choice and stay),
        or when it already has a resume or a saved job for the same company and role.
        Each added job keeps the time it was first found, so the queue stays oldest first.
        """
        at = now or utcnow()
        candidates: dict[str, dict[str, Any]] = {}
        for job in jobs:
            key = str(job.get("urlKey") or "").strip()
            url = str(job.get("url") or "").strip()
            found = _parse_time(job.get("foundAt"))
            if not key or not url or found is None or key in candidates:
                continue
            candidates[key] = {**job, "urlKey": key, "url": url, "foundAt": found}
        if not candidates:
            return 0

        with self.database.session() as session:
            existing = {
                row.url_key: row
                for row in session.scalars(select(SavedJob).where(SavedJob.url_key.in_(list(candidates))))
            }
            known = set(existing)
            rows: list[dict[str, Any]] = []
            restored = 0
            for key, job in candidates.items():
                previous = existing.get(key)
                if (
                    previous is not None
                    and previous.deleted_at is not None
                    and previous.attention_reason == SHARED_ACCESS_REMOVED
                    and key not in context.generated_urls
                ):
                    # Taken out when this profile could only see its own finds; approved again now.
                    previous.deleted_at = None
                    previous.attention_reason = None
                    previous.shared = not bool(job.get("mine"))
                    previous.updated_at = at
                    previous.dirty = True
                    restored += 1
                    continue
                if key in known or key in context.generated_urls:
                    continue
                identity = job_key(job.get("company"), job.get("role"))
                if identity is not None and (identity in context.generated_keys or identity in context.saved_keys):
                    continue
                if identity is not None:
                    context.saved_keys.add(identity)
                site = job.get("sourceSite")
                rows.append(
                    {
                        "id": new_id(),
                        "source_site": site if site in SOURCE_SITES else "other",
                        "url": job["url"],
                        "url_key": key,
                        "role": job.get("role") or None,
                        "company": job.get("company") or None,
                        "jd_text": job.get("jdText") or None,
                        "created_at": job["foundAt"],
                        "updated_at": at,
                        "dirty": True,
                        "published_at": at,
                        # This profile's own find from another of its PCs is not "shared".
                        "shared": not bool(job.get("mine")),
                    }
                )
            if rows:
                session.execute(insert(SavedJob), rows)
        return len(rows) + restored

    def shared_job_keys(self) -> list[str]:
        """Jobs in the list that came from the shared list (not yet confirmed as this profile's own)."""
        with self.database.session() as session:
            return list(
                session.scalars(
                    select(SavedJob.url_key).where(SavedJob.deleted_at.is_(None), SavedJob.shared.is_(True))
                )
            )

    def apply_shared_ownership(self, mine: Iterable[str], foreign: Iterable[str], now: datetime | None = None) -> int:
        """This profile may only see its own finds: its own lose the Shared mark, other people's
        leave the list. Returns how many left.

        A removed job is marked so that a removal does not spread to this profile's other PCs
        as if it had been removed by hand, and so it comes back if access is approved later.
        """
        at = now or utcnow()
        mine_keys, foreign_keys = list(set(mine)), list(set(foreign))
        removed = 0
        with self.database.session() as session:
            for start in range(0, len(mine_keys), 500):
                session.execute(
                    update(SavedJob)
                    .where(SavedJob.url_key.in_(mine_keys[start : start + 500]), SavedJob.shared.is_(True))
                    .values(shared=False)
                )
            for start in range(0, len(foreign_keys), 500):
                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(SavedJob)
                        .where(
                            SavedJob.url_key.in_(foreign_keys[start : start + 500]),
                            SavedJob.deleted_at.is_(None),
                            SavedJob.shared.is_(True),
                        )
                        .values(deleted_at=at, updated_at=at, dirty=True, attention_reason=SHARED_ACCESS_REMOVED)
                    ),
                )
                removed += result.rowcount or 0
        return removed

    def set_attention(self, job_id: str, reason: str | None, now: datetime | None = None) -> None:
        """Set a job aside ("page needs sign-in"), or clear the flag with `None`."""
        with self.database.session() as session:
            job = session.get(SavedJob, job_id)
            if job is None or (job.attention_reason or None) == (reason or None):
                return
            job.attention_reason = (reason or "")[:200] or None
            job.updated_at = now or utcnow()
            job.dirty = True

    # ------------------------------------------------------------------
    # Skipped jobs (audit log)
    # ------------------------------------------------------------------

    def log_skip(
        self,
        *,
        url: str,
        role: str | None,
        company: str | None,
        reason: str,
        detail: str | None = None,
        now: datetime | None = None,
    ) -> None:
        with self.database.session() as session:
            session.add(
                SkippedJob(
                    url=url,
                    role=role,
                    company=company,
                    reason=reason,
                    detail=(detail or "")[:500] or None,
                    created_at=now or utcnow(),
                )
            )

    def skip_saved_job(
        self,
        job_id: str,
        *,
        reason: str,
        detail: str | None = None,
        label: str | None = None,
        keep_saved: bool = False,
        now: datetime | None = None,
    ) -> None:
        """Close a job without a resume, in one transaction.

        The job is written to the skipped log and STAYS in Saved Jobs, marked with why
        (`label`, else `detail` or `reason`): runs leave it out unless asked to retry
        skipped jobs, and the user can remove it. `keep_saved` is for a job that needs the
        user (a blocked page): it is flagged as needing attention instead.
        """
        at = now or utcnow()
        with self.database.session() as session:
            job = session.get(SavedJob, job_id)
            if job is None:
                return
            session.add(
                SkippedJob(
                    url=job.url,
                    role=job.role,
                    company=job.company,
                    reason=reason,
                    detail=(detail or "")[:500] or None,
                    created_at=at,
                )
            )
            if keep_saved:
                job.attention_reason = (detail or reason)[:200]
                job.skip_reason = None
                job.skipped_at = None
            else:
                job.skip_reason = (label or detail or reason)[:200]
                job.skipped_at = at
                job.attention_reason = None
            job.updated_at = at
            job.dirty = True

    def unskip_saved_jobs(self, job_ids: Sequence[str], now: datetime | None = None) -> int:
        """Put skipped jobs back in the queue (their skipped-log entries stay). Returns how many."""
        if not job_ids:
            return 0
        at = now or utcnow()
        count = 0
        with self.database.session() as session:
            for job_id in job_ids:
                job = session.get(SavedJob, job_id)
                if job is None or job.skip_reason is None:
                    continue
                job.skip_reason = None
                job.skipped_at = None
                job.updated_at = at
                job.dirty = True
                count += 1
        return count

    def list_skips(self, limit: int = 200) -> list[SkippedJob]:
        with self.database.session() as session:
            return list(session.scalars(select(SkippedJob).order_by(SkippedJob.created_at.desc()).limit(limit)))

    # ------------------------------------------------------------------
    # Generated resumes
    # ------------------------------------------------------------------

    def save_generated(
        self,
        *,
        saved_job_id: str | None,
        candidate_name: str,
        role: str,
        company: str,
        jd_url: str,
        apply_url: str | None,
        source_url: str | None,
        url_key: str | None,
        jd_text: str,
        chat_url: str | None,
        chat_id: str | None,
        resume_json: str,
        now: datetime | None = None,
    ) -> GeneratedResume:
        """Store a validated resume and take its job off the saved list, atomically."""
        json.loads(resume_json)  # never store text that is not JSON
        at = now or utcnow()
        with self.database.session() as session:
            resume = GeneratedResume(
                candidate_name=candidate_name,
                role=role,
                company=company,
                jd_url=jd_url,
                apply_url=apply_url,
                source_url=source_url,
                url_key=url_key,
                jd_text=jd_text,
                chat_url=chat_url,
                chat_id=chat_id,
                resume_json=resume_json,
                status="generated",
                created_at=at,
                updated_at=at,
                dirty=True,
            )
            session.add(resume)
            if saved_job_id:
                job = session.get(SavedJob, saved_job_id)
                if job is not None and job.deleted_at is None:
                    job.deleted_at = at
                    job.attention_reason = None
                    job.updated_at = at
                    job.dirty = True
            return resume

    def list_resumes(self, filters: ResumeFilter | None = None, *, light: bool = False) -> list[GeneratedResume]:
        """The resumes matching `filters`. With `light`, `jd_text` and `resume_json` are not loaded
        (and must not be read from the returned rows)."""
        f = filters or ResumeFilter()
        with self.database.session() as session:
            query = select(GeneratedResume)
            if not f.include_deleted:
                query = query.where(GeneratedResume.deleted_at.is_(None))
            term = f.search.strip()
            if term:
                like = f"%{term}%"
                query = query.where(or_(GeneratedResume.company.ilike(like), GeneratedResume.role.ilike(like)))
            if f.statuses:
                query = query.where(GeneratedResume.status.in_(f.statuses))
            column = getattr(GeneratedResume, f.date_field)
            if f.date_from is not None:
                query = query.where(column >= f.date_from)
            if f.date_to is not None:
                query = query.where(column < f.date_to)
            order = GeneratedResume.created_at.desc() if f.newest_first else GeneratedResume.created_at.asc()
            query = query.order_by(order, GeneratedResume.id)
            if light:
                # Tables and the dashboard do not need the job description or the resume JSON:
                # with thousands of records those are tens of megabytes.
                query = query.options(defer(GeneratedResume.jd_text), defer(GeneratedResume.resume_json))
            return list(session.scalars(query))

    def get_resume(self, resume_id: str) -> GeneratedResume | None:
        with self.database.session() as session:
            return session.get(GeneratedResume, resume_id)

    def resume_count(self) -> int:
        with self.database.session() as session:
            return int(
                session.scalar(
                    select(func.count()).select_from(GeneratedResume).where(GeneratedResume.deleted_at.is_(None))
                )
                or 0
            )

    def set_status(self, resume_id: str, status: str, now: datetime | None = None) -> GeneratedResume | None:
        at = now or utcnow()
        with self.database.session() as session:
            resume = session.get(GeneratedResume, resume_id)
            if resume is None:
                return None
            previous = resume.status
            if apply_status(resume, status, at):
                session.add(StatusEvent(generated_resume_id=resume.id, from_status=previous, to_status=status, at=at))
            return resume

    def status_events(self, resume_id: str) -> list[StatusEvent]:
        with self.database.session() as session:
            return list(
                session.scalars(
                    select(StatusEvent).where(StatusEvent.generated_resume_id == resume_id).order_by(StatusEvent.at)
                )
            )

    # ------------------------------------------------------------------
    # Prompt and original resume (local only)
    # ------------------------------------------------------------------

    def assets(self) -> UserAssets:
        with self.database.session() as session:
            assets = session.get(UserAssets, 1)
            if assets is None:
                assets = UserAssets(id=1)
                session.add(assets)
            return assets

    def set_prompt(self, text: str, filename: str) -> None:
        with self.database.session() as session:
            assets = session.get(UserAssets, 1) or UserAssets(id=1)
            assets.prompt_text = text
            assets.prompt_filename = filename
            assets.updated_at = utcnow()
            session.add(assets)

    def set_original_resume(self, text: str | None, filename: str | None) -> None:
        with self.database.session() as session:
            assets = session.get(UserAssets, 1) or UserAssets(id=1)
            assets.original_resume_text = text
            assets.original_resume_filename = filename
            assets.updated_at = utcnow()
            session.add(assets)

    # ------------------------------------------------------------------
    # Sync
    # ------------------------------------------------------------------

    def dirty_resumes(self, limit: int) -> list[GeneratedResume]:
        with self.database.session() as session:
            return list(
                session.scalars(
                    select(GeneratedResume)
                    .where(GeneratedResume.dirty.is_(True), GeneratedResume.deleted_at.is_(None))
                    .order_by(GeneratedResume.updated_at)
                    .limit(limit)
                )
            )

    def dirty_saved_jobs(self, limit: int) -> list[SavedJob]:
        with self.database.session() as session:
            return list(
                session.scalars(
                    select(SavedJob).where(SavedJob.dirty.is_(True)).order_by(SavedJob.updated_at).limit(limit)
                )
            )

    def pending_count(self) -> int:
        """Rows still waiting to reach the web app (rejected rows are not waiting)."""
        with self.database.session() as session:
            resumes = session.scalar(
                select(func.count())
                .select_from(GeneratedResume)
                .where(
                    GeneratedResume.dirty.is_(True),
                    GeneratedResume.deleted_at.is_(None),
                    GeneratedResume.sync_error.is_(None),
                )
            )
            jobs = session.scalar(select(func.count()).select_from(SavedJob).where(SavedJob.dirty.is_(True)))
            return int(resumes or 0) + int(jobs or 0)

    def rejected_resumes(self) -> list[GeneratedResume]:
        with self.database.session() as session:
            return list(
                session.scalars(
                    select(GeneratedResume)
                    .where(GeneratedResume.sync_error.is_not(None), GeneratedResume.deleted_at.is_(None))
                    .options(defer(GeneratedResume.jd_text), defer(GeneratedResume.resume_json))
                )
            )

    def rejected_saved_jobs(self) -> list[SavedJob]:
        with self.database.session() as session:
            return list(session.scalars(select(SavedJob).where(SavedJob.sync_error.is_not(None))))

    def rejected_count(self) -> int:
        with self.database.session() as session:
            resumes = session.scalar(
                select(func.count())
                .select_from(GeneratedResume)
                .where(GeneratedResume.sync_error.is_not(None), GeneratedResume.deleted_at.is_(None))
            )
            jobs = session.scalar(select(func.count()).select_from(SavedJob).where(SavedJob.sync_error.is_not(None)))
            return int(resumes or 0) + int(jobs or 0)

    def apply_push_results(
        self,
        *,
        resume_results: Sequence[dict[str, Any]],
        job_results: Sequence[dict[str, Any]],
        sent_resumes: Sequence[PushSnapshot],
        sent_jobs: Sequence[PushSnapshot],
        now: datetime | None = None,
    ) -> tuple[int, int]:
        """Record what the server said about a batch.

        Only accepted rows are marked clean, and only if they have not been
        edited since they were sent. Returns (accepted, rejected).
        """
        at = now or utcnow()
        sent_resume_at = {item.id: item.updated_at for item in sent_resumes}
        sent_job_at = {item.id: item.updated_at for item in sent_jobs}
        accepted = rejected = 0

        with self.database.session() as session:
            for result in resume_results:
                row_id = result.get("id")
                if not isinstance(row_id, str) or row_id not in sent_resume_at:
                    continue
                resume = session.get(GeneratedResume, row_id)
                if resume is None:
                    continue
                outcome = result.get("result")
                if outcome in ("created", "updated", "unchanged"):
                    accepted += 1
                    resume.synced_at = at
                    resume.sync_error = None
                    server_id = result.get("serverId")
                    if isinstance(server_id, str):
                        resume.server_id = server_id
                    if resume.updated_at == sent_resume_at[row_id]:
                        resume.dirty = False
                elif result.get("code") == "deleted_on_web":
                    # Not an error: the user deleted it there. Hide it here and stop sending it.
                    resume.deleted_at = resume.deleted_at or at
                    resume.dirty = False
                    resume.sync_error = None
                elif result.get("code") == "database_error":
                    # The server's problem, not the row's: leave it dirty and try again later.
                    continue
                else:
                    rejected += 1
                    resume.sync_error = str(result.get("reason") or result.get("code") or "Rejected by the web app")[
                        :500
                    ]
                    # Stays dirty: it is sent again once the user (or an app update) has fixed it,
                    # but it does not count as "waiting" and never blocks the other rows.

            for result in job_results:
                row_id = result.get("id")
                if not isinstance(row_id, str) or row_id not in sent_job_at:
                    continue
                job = session.get(SavedJob, row_id)
                if job is None:
                    continue
                if result.get("result") in ("created", "updated", "unchanged"):
                    accepted += 1
                    job.synced_at = at
                    job.sync_error = None
                    if job.updated_at == sent_job_at[row_id]:
                        job.dirty = False
                elif result.get("code") != "database_error":
                    rejected += 1
                    # A saved job the server will never take (e.g. a non-http URL) is only a
                    # backup copy: stop retrying it, but keep the reason for the Sync panel.
                    job.sync_error = str(result.get("reason") or result.get("code") or "Rejected by the web app")[:500]
                    job.dirty = False

        return accepted, rejected

    def merge_remote(
        self,
        remote_resumes: Sequence[dict[str, Any]],
        deleted: Sequence[dict[str, Any]],
        now: datetime | None = None,
    ) -> MergeResult:
        """Bring web-side changes into the local file.

        The newest `status_changed_at` wins. Milestones are merged (the
        earliest of each) and never cleared. A record this PC has never seen
        (a new PC, a restored account) is created when the server sent it in
        full.
        """
        at = now or utcnow()
        changed = 0
        missing: list[str] = []
        created_ids: list[str] = []

        with self.database.session() as session:
            for remote in remote_resumes:
                row_id = remote.get("id")
                if not isinstance(row_id, str):
                    continue
                local = session.get(GeneratedResume, row_id)
                remote_status = str(remote.get("status") or "generated")
                if remote_status not in STATUSES:
                    remote_status = "generated"
                remote_changed = _parse(remote.get("statusChangedAt"))

                if local is None:
                    resume_json = remote.get("resumeJson")
                    jd_text = remote.get("jdText")
                    if not resume_json or not jd_text:
                        missing.append(row_id)  # a status-only pull cannot create a record
                        continue
                    created = _parse(remote.get("createdAt")) or at
                    session.add(
                        GeneratedResume(
                            id=row_id,
                            candidate_name=str(remote.get("candidateName") or ""),
                            role=str(remote.get("role") or ""),
                            company=str(remote.get("company") or ""),
                            jd_url=str(remote.get("jdUrl") or ""),
                            apply_url=remote.get("applyUrl") or None,
                            source_url=None,
                            # The page it was made from, so this PC knows the job is done.
                            url_key=_key_of(remote.get("jdUrl")),
                            jd_text=str(jd_text),
                            chat_url=remote.get("chatUrl") or None,
                            chat_id=None,
                            resume_json=resume_json if isinstance(resume_json, str) else json.dumps(resume_json),
                            status=remote_status,
                            created_at=created,
                            updated_at=at,
                            status_changed_at=remote_changed,
                            applied_at=_parse(remote.get("appliedAt")),
                            shortlisted_at=_parse(remote.get("shortlistedAt")),
                            rejected_at=_parse(remote.get("rejectedAt")),
                            synced_at=at,
                            dirty=False,
                            server_id=remote.get("serverId") or None,
                        )
                    )
                    changed += 1
                    created_ids.append(row_id)
                    continue

                before = (
                    local.status,
                    local.status_changed_at,
                    local.applied_at,
                    local.shortlisted_at,
                    local.rejected_at,
                )

                remote_wins = remote_changed is not None and (
                    local.status_changed_at is None or remote_changed > local.status_changed_at
                )
                if remote_wins and local.status != remote_status:
                    session.add(
                        StatusEvent(
                            generated_resume_id=local.id,
                            from_status=local.status,
                            to_status=remote_status,
                            at=remote_changed or at,
                        )
                    )
                if remote_wins:
                    local.status = remote_status
                    local.status_changed_at = remote_changed

                local.applied_at = _earliest(local.applied_at, _parse(remote.get("appliedAt")))
                local.shortlisted_at = _earliest(local.shortlisted_at, _parse(remote.get("shortlistedAt")))
                local.rejected_at = _earliest(local.rejected_at, _parse(remote.get("rejectedAt")))
                server_id = remote.get("serverId")
                if isinstance(server_id, str):
                    local.server_id = server_id

                after = (
                    local.status,
                    local.status_changed_at,
                    local.applied_at,
                    local.shortlisted_at,
                    local.rejected_at,
                )
                if after != before:
                    # `updated_at` is deliberately left alone: a merge is not a local edit,
                    # so it must not make the row look newer than what was pushed.
                    changed += 1

            for item in deleted:
                row_id = item.get("id")
                if not isinstance(row_id, str):
                    continue
                local = session.get(GeneratedResume, row_id)
                if local is not None and local.deleted_at is None:
                    local.deleted_at = _parse(item.get("deletedAt")) or at
                    local.dirty = False
                    changed += 1

        return MergeResult(changed, tuple(missing), tuple(created_ids))

    # ------------------------------------------------------------------
    # Several PCs on one profile
    # ------------------------------------------------------------------

    def backfill_resume_keys(self) -> list[str]:
        """Give resumes that came from another PC their page key (older builds left it empty).

        Returns the ids that got one, so their saved jobs can be retired here too.
        """
        filled: list[str] = []
        with self.database.session() as session:
            rows = session.execute(
                select(GeneratedResume.id, GeneratedResume.jd_url).where(
                    GeneratedResume.url_key.is_(None), GeneratedResume.deleted_at.is_(None)
                )
            ).all()
            for row_id, jd_url in rows:
                key = _key_of(jd_url)
                if key:
                    session.execute(update(GeneratedResume).where(GeneratedResume.id == row_id).values(url_key=key))
                    filled.append(row_id)
        return filled

    def retire_jobs_done_elsewhere(self, resume_ids: Sequence[str], now: datetime | None = None) -> int:
        """Take jobs that already have a resume (made on another PC) out of this PC's queue.

        A saved job matches by its page (the same link) or by company and role, the same
        test Check duplicates uses. Each one goes to the skipped log. Returns how many.
        """
        if not resume_ids:
            return 0
        at = now or utcnow()
        with self.database.session() as session:
            keys: set[str] = set()
            identities: set[str] = set()
            for start in range(0, len(resume_ids), 500):
                chunk = list(resume_ids[start : start + 500])
                for key, company, role in session.execute(
                    select(GeneratedResume.url_key, GeneratedResume.company, GeneratedResume.role).where(
                        GeneratedResume.id.in_(chunk), GeneratedResume.deleted_at.is_(None)
                    )
                ):
                    if key:
                        keys.add(key)
                    identity = job_key(company, role)
                    if identity is not None:
                        identities.add(identity)
            if not keys and not identities:
                return 0
            remove: list[tuple[str, str, str | None, str | None]] = []
            for job_id, job_url, job_url_key, job_company, job_role in session.execute(
                select(SavedJob.id, SavedJob.url, SavedJob.url_key, SavedJob.company, SavedJob.role).where(
                    SavedJob.deleted_at.is_(None)
                )
            ):
                if job_url_key in keys or job_key(job_company, job_role) in identities:
                    remove.append((job_id, job_url, job_company, job_role))
            for start in range(0, len(remove), 500):
                chunk_rows = remove[start : start + 500]
                session.execute(
                    update(SavedJob)
                    .where(SavedJob.id.in_([row[0] for row in chunk_rows]))
                    .values(deleted_at=at, updated_at=at, dirty=True)
                )
                session.execute(
                    insert(SkippedJob),
                    [
                        {
                            "id": new_id(),
                            "url": url,
                            "role": role,
                            "company": company,
                            "reason": "duplicate",
                            "detail": "A resume was already generated for this job on another PC",
                            "created_at": at,
                        }
                        for _id, url, company, role in chunk_rows
                    ],
                )
        return len(remove)

    def apply_remote_removals(self, urls: Iterable[str], now: datetime | None = None) -> int:
        """Remove jobs this profile removed (or generated) on another PC. Returns how many."""
        return self.apply_removed_jobs([{"url": url} for url in urls], now)

    def apply_removed_jobs(self, items: Iterable[dict[str, Any]], now: datetime | None = None) -> int:
        """Remove the saved jobs the server reports as removed: by this profile on another PC, or
        because this profile may only see its own finds (reason SHARED_ACCESS_REMOVED, kept on the
        row so the job comes back if an administrator approves the profile later).

        Each item names the job by `urlKey` (a job typed in by hand has no link) or by `url`.
        Returns how many jobs left this PC's list.
        """
        plain: set[str] = set()
        withdrawn: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            key = str(item.get("urlKey") or "") or _key_of(item.get("url")) or ""
            if not key:
                continue
            (withdrawn if item.get("reason") == SHARED_ACCESS_REMOVED else plain).add(key)
        at = now or utcnow()
        removed = 0
        with self.database.session() as session:
            for keys, values in (
                # Sent back too, so the server shows this PC's copy as removed as well.
                (plain, {"deleted_at": at, "updated_at": at, "dirty": True}),
                (
                    withdrawn,
                    {"deleted_at": at, "updated_at": at, "dirty": True, "attention_reason": SHARED_ACCESS_REMOVED},
                ),
            ):
                key_list = list(keys)
                for start in range(0, len(key_list), 500):
                    result = cast(
                        CursorResult[Any],
                        session.execute(
                            update(SavedJob)
                            .where(SavedJob.url_key.in_(key_list[start : start + 500]), SavedJob.deleted_at.is_(None))
                            .values(**values)
                        ),
                    )
                    removed += result.rowcount or 0
        return removed

    def sync_state(self) -> SyncState:
        with self.database.session() as session:
            state = session.get(SyncState, 1)
            if state is None:
                state = SyncState(id=1)
                session.add(state)
            return state

    def update_sync_state(self, **values: Any) -> None:
        with self.database.session() as session:
            state = session.get(SyncState, 1) or SyncState(id=1)
            for key, value in values.items():
                setattr(state, key, value)
            session.add(state)


def _key_of(url: object) -> str | None:
    """A page link reduced to its job identity (see `job_rules.url_key`), or None."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    try:
        return job_url_key(url) or None
    except ValueError:
        return None
