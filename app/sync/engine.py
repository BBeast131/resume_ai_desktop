"""Sync: local SQLite ⇄ Supabase, directly (no web app in between).

One sync is normally two tiny calls:

1. `desktop_sync_heads` answers "anything new?" with two numbers. When they
   match this PC's bookmarks and nothing is waiting here, the sync ends.
2. Otherwise `desktop_sync_exchange` sends the rows changed here (dirty only,
   at most 50 of each kind), publishes this profile's new finds on the shared
   job list, and returns the rows changed since the bookmarks: resumes in slim
   form (status and links), deletions, removed saved jobs, and new jobs from
   the shared list. It repeats only while either side still has more.

A resume made on another PC arrives slim; its full record is then fetched with
`desktop_fetch_resumes`, 25 at a time.

It never blocks the UI: it is plain asyncio and the database calls are short.
It works after days offline: dirty rows simply wait, and the bookmarks pick up
where they stopped.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from app.data.models import GeneratedResume, SavedJob
from app.data.store import PushSnapshot, Store
from app.data.types import to_iso, utcnow
from app.sync.api_client import ApiError, OfflineError

log = logging.getLogger(__name__)

SyncPhase = Literal["idle", "syncing", "offline", "error"]

BATCH_MAX_ROWS = 50
#: Keep each request well under the API gateway's body limit.
BATCH_MAX_BYTES = 1_500_000
#: Seconds to wait before trying again after a failure: 1, 2, 5, 15 minutes, then every 15.
BACKOFF_SECONDS = (60, 120, 300, 900)
#: Full records fetched per request (each carries a job description and a resume).
FETCH_BATCH = 25
#: A job that already left this profile's list is shared only if found this recently,
#: and a profile's first read of the shared list starts this far back.
SHARED_HISTORY = timedelta(days=14)
SHARED_ROLE_MAX = 160
SHARED_JD_MAX = 30_000
#: Requests in one sync at most (a backlog of thousands of rows still drains).
MAX_ROUNDS = 400


class Rpc(Protocol):
    async def call(self, function: str, **args: Any) -> Any: ...


@dataclass(frozen=True)
class SyncStatus:
    phase: SyncPhase = "idle"
    pending: int = 0
    rejected: int = 0
    last_push_at: datetime | None = None
    last_pull_at: datetime | None = None
    last_error: str | None = None

    @property
    def last_synced_at(self) -> datetime | None:
        moments = [value for value in (self.last_push_at, self.last_pull_at) if value is not None]
        return max(moments) if moments else None


def _stamp(value: datetime | None) -> str | None:
    return to_iso(value) if value is not None else None


def resume_payload(resume: GeneratedResume) -> dict[str, Any]:
    return {
        "id": resume.id,
        "candidateName": resume.candidate_name,
        "role": resume.role,
        "company": resume.company,
        # A resume for a job typed in by hand may have no link.
        "jdUrl": resume.jd_url or None,
        "applyUrl": resume.apply_url,
        "jdText": resume.jd_text,
        "chatUrl": resume.chat_url,
        "resumeJson": resume.resume_json,
        "status": resume.status,
        "createdAt": to_iso(resume.created_at),
        "statusChangedAt": _stamp(resume.status_changed_at),
        "appliedAt": _stamp(resume.applied_at),
        "shortlistedAt": _stamp(resume.shortlisted_at),
        "rejectedAt": _stamp(resume.rejected_at),
    }


def saved_job_payload(job: SavedJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "sourceSite": job.source_site,
        "url": job.url or None,
        "urlKey": job.url_key,
        "role": job.role[:160] if job.role else None,
        "company": job.company[:160] if job.company else None,
        "attentionReason": job.attention_reason[:200] if job.attention_reason else None,
        # Shown by the web app's Saved Jobs ("Skipped" filter); an older server ignores it.
        "skipReason": job.skip_reason[:200] if job.skip_reason else None,
        "createdAt": to_iso(job.created_at),
        "deletedAt": _stamp(job.deleted_at),
    }


def public_job_payload(job: SavedJob) -> dict[str, Any]:
    return {
        "url": job.url,
        "urlKey": job.url_key,
        "sourceSite": job.source_site if job.source_site in ("jobright", "hiring_cafe") else "other",
        "role": job.role[:SHARED_ROLE_MAX] if job.role else None,
        "company": job.company[:SHARED_ROLE_MAX] if job.company else None,
        "jdText": job.jd_text[:SHARED_JD_MAX] if job.jd_text else None,
        "foundAt": to_iso(job.created_at),
    }


def shareable(job: SavedJob) -> bool:
    """A job typed in by hand without a link is never put on the shared list."""
    return bool(job.url) and job.url.startswith(("http://", "https://")) and not job.url_key.startswith("manual:")


def plan_batches(
    rows: list[dict[str, Any]], max_rows: int = BATCH_MAX_ROWS, max_bytes: int = BATCH_MAX_BYTES
) -> list[list[dict[str, Any]]]:
    """Split rows into batches that respect both the row cap and the size cap."""
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for row in rows:
        weight = len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + 1
        if current and (len(current) >= max_rows or size + weight > max_bytes):
            batches.append(current)
            current, size = [], 0
        current.append(row)
        size += weight
    if current:
        batches.append(current)
    return batches


@dataclass
class _Round:
    """What one exchange sends (and what it must remember about what it sent)."""

    resumes: list[dict[str, Any]]
    jobs: list[dict[str, Any]]
    publish: list[dict[str, Any]]
    publish_ids: list[str]
    resume_snapshots: dict[str, PushSnapshot]
    job_snapshots: dict[str, PushSnapshot]

    @property
    def empty(self) -> bool:
        return not (self.resumes or self.jobs or self.publish)


class SyncEngine:
    def __init__(
        self,
        store: Store,
        rpc: Rpc,
        on_change: Callable[[SyncStatus], None] | None = None,
        device_id: str = "",
    ) -> None:
        self.store = store
        self.rpc = rpc
        self.on_change = on_change
        #: Which PC this is (claims are per PC). Set from Settings.
        self.device_id = device_id
        #: Called when a pull changed local rows, so open pages can refresh.
        self.on_data_changed: Callable[[], None] | None = None
        #: Called with how many jobs came in from the shared list.
        self.on_jobs_shared: Callable[[int], None] | None = None
        self._lock = asyncio.Lock()
        self._failures = 0
        self._again = False
        #: The server's error code for the last failed sync (`UNAUTHENTICATED` means "sign in again").
        self.last_error_code: str | None = None
        #: Requests made by the last sync (heads, exchanges, fetches): for tests and the log.
        self.last_requests = 0
        self.status = self._read_status("idle")

    # -- status ------------------------------------------------------------------

    def _read_status(self, phase: SyncPhase, error: str | None = None) -> SyncStatus:
        state = self.store.sync_state()
        return SyncStatus(
            phase=phase,
            pending=self.store.pending_count(),
            rejected=self.store.rejected_count(),
            last_push_at=state.last_push_at,
            last_pull_at=state.last_pull_at,
            last_error=error if error is not None else (state.last_error if phase in ("offline", "error") else None),
        )

    def _publish(self, status: SyncStatus) -> None:
        self.status = status
        if self.on_change is not None:
            self.on_change(status)

    def refresh_status(self) -> SyncStatus:
        """Re-count pending rows (after a local change) without talking to the server."""
        phase: SyncPhase = "syncing" if self._lock.locked() else self.status.phase
        status = self._read_status(phase)
        if phase in ("offline", "error"):
            status = replace(status, last_error=self.status.last_error)
        self._publish(status)
        return status

    @property
    def retry_delay(self) -> int | None:
        """Seconds until the next automatic retry, or None when the last sync succeeded."""
        if self._failures == 0:
            return None
        return BACKOFF_SECONDS[min(self._failures, len(BACKOFF_SECONDS)) - 1]

    # -- the sync itself -----------------------------------------------------------

    async def sync(self) -> SyncStatus:
        """Send what changed here, take in what changed elsewhere. Safe to call at any time;
        overlapping calls are folded into one more run."""
        if self._lock.locked():
            self._again = True
            return self.status

        async with self._lock:
            while True:
                self._again = False
                self.last_requests = 0
                self._publish(self._read_status("syncing"))
                try:
                    changed, shared = await self._run()
                except OfflineError as error:
                    self._failures += 1
                    self.last_error_code = error.code
                    self.store.update_sync_state(last_error=error.message)
                    self._publish(self._read_status("offline", error.message))
                    return self.status
                except Exception as error:  # noqa: BLE001 - a sync must never be left "Syncing…"
                    if not isinstance(error, ApiError):
                        log.error("sync.crashed %s", type(error).__name__)
                        error = ApiError("Sync stopped unexpectedly. It will be tried again.", "INTERNAL")
                    self._failures += 1
                    self.last_error_code = error.code
                    log.warning("sync.failed code=%s status=%s", error.code, error.status)
                    self.store.update_sync_state(last_error=error.message)
                    self._publish(self._read_status("error", error.message))
                    return self.status

                self._failures = 0
                self.last_error_code = None
                self.store.update_sync_state(last_error=None)
                if changed and self.on_data_changed is not None:
                    self.on_data_changed()
                if shared and self.on_jobs_shared is not None:
                    self.on_jobs_shared(shared)
                if not self._again:
                    break

            self._publish(self._read_status("idle"))
            return self.status

    async def _call(self, function: str, **args: Any) -> Any:
        self.last_requests += 1
        return await self.rpc.call(function, **args)

    def _waiting_here(self, since: datetime) -> bool:
        # Rows the server refused stay dirty and are offered again (rare: one small request).
        if self.store.dirty_resumes(1) or self.store.dirty_saved_jobs(1):
            return True
        return any(shareable(job) for job in self.store.unpublished_jobs(since=since, limit=BATCH_MAX_ROWS))

    async def _run(self) -> tuple[int, int]:
        """One sync. Returns (local rows changed by the pull, jobs added from the shared list)."""
        store = self.store
        # Resumes pulled by older builds have no page key: give them one, and take their jobs
        # out of this PC's queue, so nothing made on the other PC is generated here again.
        retired = 0
        backfilled = store.backfill_resume_keys()
        if backfilled:
            retired += store.retire_jobs_done_elsewhere(backfilled)

        state = store.sync_state()
        history_start = utcnow() - SHARED_HISTORY
        own_cursor = state.own_cursor
        shared_cursor = state.shared_cursor
        previous_scope = state.shared_scope

        # 1. Anything new? A few bytes when nothing changed on either side.
        if own_cursor is not None and shared_cursor is not None and not self._waiting_here(history_start):
            heads = await self._call("desktop_sync_heads")
            if (
                isinstance(heads, dict)
                and int(heads.get("own") or 0) <= own_cursor
                and int(heads.get("shared") or 0) <= shared_cursor
                and (heads.get("scope") or previous_scope) == previous_scope
            ):
                store.update_sync_state(last_pull_at=utcnow())
                log.info("sync.up_to_date requests=%d", self.last_requests)
                if retired:
                    self._again = True
                return retired, 0

        # 2. Exchange until both sides are done.
        cursor = own_cursor or 0
        since: str | None = None
        if shared_cursor is None:
            shared_cursor = 0
            since = to_iso(history_start)
        sent: set[str] = set()
        changed = retired
        added = 0
        removed = 0
        context = store.shared_import_context()

        for _round in range(MAX_ROUNDS):
            batch = self._next_round(sent, history_start)
            result = await self._call(
                "desktop_sync_exchange",
                p_push={
                    "generatedResumes": batch.resumes,
                    "savedJobs": batch.jobs,
                    "publish": batch.publish,
                    "device": self.device_id or None,
                },
                p_cursor=cursor,
                p_shared_cursor=shared_cursor,
                p_shared_since=since,
            )
            if not isinstance(result, dict):
                raise ApiError("Supabase sent an answer the app could not read.", "BAD_RESPONSE")
            now = utcnow()

            # What the server said about the rows sent.
            if batch.resumes or batch.jobs:
                accepted, rejected = store.apply_push_results(
                    resume_results=list(result.get("generatedResumes") or []),
                    job_results=list(result.get("savedJobs") or []),
                    sent_resumes=list(batch.resume_snapshots.values()),
                    sent_jobs=list(batch.job_snapshots.values()),
                )
                store.update_sync_state(last_push_at=now)
                log.info(
                    "sync.pushed resumes=%d jobs=%d accepted=%d rejected=%d",
                    len(batch.resumes),
                    len(batch.jobs),
                    accepted,
                    rejected,
                )
            if batch.publish_ids:
                # A row the server refused will never be accepted: it is not retried either.
                store.mark_published(batch.publish_ids)
            sent.update(batch.resume_snapshots)
            sent.update(batch.job_snapshots)
            sent.update(batch.publish_ids)

            # This account's changes made elsewhere (another PC, the web page).
            merged = store.merge_remote(list(result.get("remoteResumes") or []), list(result.get("deleted") or []))
            changed += merged.changed
            created = list(merged.created)
            missing = list(merged.missing)
            for start in range(0, len(missing), FETCH_BATCH):
                full = await self._call("desktop_fetch_resumes", p_ids=missing[start : start + FETCH_BATCH])
                more_created = store.merge_remote(list(full or []), [])
                changed += more_created.changed
                created.extend(more_created.created)
            # A resume made on another PC: its job leaves this PC's queue.
            changed += store.retire_jobs_done_elsewhere(created)
            # Jobs this profile removed (or generated) on another PC, or that it may no longer see.
            removed += store.apply_removed_jobs(list(result.get("removedJobs") or []))

            try:
                cursor = max(cursor, int(result.get("cursor") or 0))
            except (TypeError, ValueError):
                pass
            store.update_sync_state(own_cursor=cursor, last_pull_at=now)

            # The shared job list.
            scope = "own" if result.get("scope") == "own" else "all"
            if scope == "all" and previous_scope == "own":
                # Just approved by an administrator: read the recent list again from the start, so
                # other profiles' jobs (and the ones taken out earlier) arrive now.
                previous_scope = "all"
                shared_cursor = 0
                since = to_iso(history_start)
                store.update_sync_state(shared_cursor=None, shared_scope="all")
                log.info("shared_jobs.scope_changed scope=all")
                continue
            if scope != previous_scope:
                previous_scope = scope
                store.update_sync_state(shared_scope=scope)
                log.info("shared_jobs.scope_changed scope=%s", scope)
            shared_rows = [item for item in (result.get("sharedJobs") or []) if isinstance(item, dict)]
            if shared_rows:
                added += store.import_shared_jobs(shared_rows, context)
            try:
                shared_cursor = max(shared_cursor, int(result.get("sharedCursor") or 0))
            except (TypeError, ValueError):
                pass
            store.update_sync_state(shared_cursor=shared_cursor)

            more_here = not self._next_round(sent, history_start).empty
            if not (result.get("more") or result.get("sharedMore") or more_here):
                break

        if removed or added:
            log.info("sync.queue_updated removed=%d shared_added=%d", removed, added)
        log.info("sync.done requests=%d", self.last_requests)
        return changed + removed, added

    def _next_round(self, sent: set[str], history_start: datetime) -> _Round:
        """The next rows to send: dirty rows not yet sent in this sync, and unpublished finds."""
        resumes = [row for row in self.store.dirty_resumes(BATCH_MAX_ROWS * 2) if row.id not in sent]
        jobs = [row for row in self.store.dirty_saved_jobs(BATCH_MAX_ROWS * 2) if row.id not in sent]
        finds = [
            row
            for row in self.store.unpublished_jobs(since=history_start, limit=BATCH_MAX_ROWS * 2)
            if row.id not in sent
        ]
        resume_rows = plan_batches([resume_payload(row) for row in resumes])[:1]
        job_rows = plan_batches([saved_job_payload(row) for row in jobs])[:1]
        resume_batch = resume_rows[0] if resume_rows else []
        job_batch = job_rows[0] if job_rows else []
        chosen_resumes = {row["id"] for row in resume_batch}
        chosen_jobs = {row["id"] for row in job_batch}
        publish_rows: list[SavedJob] = finds[:BATCH_MAX_ROWS]
        return _Round(
            resumes=resume_batch,
            jobs=job_batch,
            publish=[public_job_payload(row) for row in publish_rows if shareable(row)],
            # Marked even when not shareable, so a job typed in by hand is never looked at again.
            publish_ids=[row.id for row in publish_rows],
            resume_snapshots={
                row.id: PushSnapshot(row.id, row.updated_at) for row in resumes if row.id in chosen_resumes
            },
            job_snapshots={row.id: PushSnapshot(row.id, row.updated_at) for row in jobs if row.id in chosen_jobs},
        )

    # -- two PCs on one profile ------------------------------------------------------

    async def claim(self, url_key: str) -> str:
        """Before a job starts: "ok", "removed" (done or removed on another PC) or "claimed"
        (another PC is generating it). Offline or any failure: "ok" (the run goes on)."""
        if not url_key or not self.device_id:
            return "ok"
        try:
            result = await self.rpc.call("desktop_claim_job", p_url_key=url_key[:2048], p_device=self.device_id)
        except Exception as error:  # noqa: BLE001 - a claim is a courtesy, never a blocker
            log.info("claim.skipped %s", type(error).__name__)
            return "ok"
        if isinstance(result, dict) and not result.get("ok"):
            reason = str(result.get("reason") or "")
            return reason if reason in ("removed", "claimed") else "ok"
        return "ok"

    async def account(self) -> dict[str, Any]:
        """The signed-in profile: role, name, whether it sees the whole shared list."""
        result = await self.rpc.call("desktop_me")
        return result if isinstance(result, dict) else {}
