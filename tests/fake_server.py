"""An in-memory stand-in for the Supabase sync functions (`desktop_*`).

It follows the same rules as the real functions in the web repo's migration
20261031000000_direct_desktop_sync.sql (idempotent by id, newest status wins,
milestones merged, tombstones, change numbers, the shared list and its
approval rule), so the sync engine can be tested end to end without a
database. The real SQL is exercised by tests/test_direct_sync_pg.py.
"""

from __future__ import annotations

import json
from typing import Any

from app.sync.api_client import ApiError, OfflineError

MARKER = "Not shared with this profile"


class SharedPool:
    """The shared job list (public_jobs), shared by every FakeServer (account) given it."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.push_calls: list[list[dict[str, Any]]] = []
        self.pull_calls: list[dict[str, Any]] = []
        #: Profiles an administrator approved for the whole list (admins too).
        self.approved: set[str] = set()
        #: False: every profile sees everything (for tests that are not about approval).
        self.scoped = False

    def scope_for(self, user: str) -> str:
        if not self.scoped:
            return "all"
        return "all" if user in self.approved else "own"

    def publish(self, jobs: list[dict[str, Any]], user: str) -> int:
        if jobs:
            self.push_calls.append(jobs)
        known = {row["urlKey"] for row in self.rows}
        added = 0
        for job in jobs:
            if not job.get("url") or not job.get("urlKey") or job["urlKey"] in known:
                continue
            known.add(job["urlKey"])
            self.rows.append({**job, "_seq": len(self.rows) + 1, "_by": user})
            added += 1
        return added

    def head(self, user: str) -> int:
        scope = self.scope_for(user)
        seqs = [row["_seq"] for row in self.rows if scope == "all" or row["_by"] == user]
        return max(seqs, default=0)

    def pull(self, after: int, since: str | None, user: str, limit: int = 50) -> tuple[list[dict[str, Any]], int, bool]:
        self.pull_calls.append({"after": after, "since": since})
        scope = self.scope_for(user)
        rows = [
            row
            for row in self.rows
            if row["_seq"] > after
            and (since is None or row["foundAt"] >= since)
            and (scope == "all" or row["_by"] == user)
        ]
        page = rows[:limit]
        jobs = [{**{k: v for k, v in row.items() if not k.startswith("_")}, "mine": row["_by"] == user} for row in page]
        return jobs, (page[-1]["_seq"] if page else after), len(rows) > limit


class FakeServer:
    """One account's view of the database functions."""

    def __init__(self, pool: SharedPool | None = None, user: str = "") -> None:
        self.pool = pool or SharedPool()
        #: The signed-in account.
        self.user = user or f"user-{id(self)}"
        self.resumes: dict[str, dict[str, Any]] = {}
        self.saved_jobs: dict[str, dict[str, Any]] = {}
        self.tombstones: dict[str, int] = {}
        self.clock = 0
        self.offline = False
        self.fail_with: ApiError | None = None
        #: The push part of every exchange (only exchanges that sent rows).
        self.push_calls: list[dict[str, Any]] = []
        #: Every exchange's bookmarks.
        self.pull_calls: list[dict[str, Any]] = []
        #: Every function called, in order.
        self.calls: list[str] = []
        self.claims: dict[str, tuple[str, int]] = {}
        #: ids the server will reject, with the reason.
        self.reject: dict[str, str] = {}
        #: Fail AFTER storing the batch, as when the answer is lost on the way back.
        self.drop_next_response = False
        #: Rows returned per exchange page (the real function returns 200).
        self.page_size = 200
        self.role = "user"

    def _tick(self) -> int:
        self.clock += 1
        return self.clock

    def _check(self) -> None:
        if self.offline:
            raise OfflineError()
        if self.fail_with is not None:
            raise self.fail_with

    # -- the RPC entry point -------------------------------------------------------------

    async def call(self, function: str, **args: Any) -> Any:
        self._check()
        self.calls.append(function)
        handler = getattr(self, "_fn_" + function, None)
        if handler is None:
            raise ApiError("not found", "NOT_FOUND", 404)
        # The real call goes through JSON both ways.
        return json.loads(json.dumps(handler(**json.loads(json.dumps(args)))))

    def _fn_desktop_me(self) -> dict[str, Any]:
        return {
            "id": self.user,
            "role": self.role,
            "fullName": "Anthony Fox",
            "email": "a@example.com",
            "sharedScope": self.pool.scope_for(self.user),
        }

    def _fn_desktop_sync_heads(self) -> dict[str, Any]:
        seqs = [row["_seq"] for row in self.resumes.values()] + [row["_seq"] for row in self.saved_jobs.values()]
        seqs += list(self.tombstones.values())
        return {
            "own": max(seqs, default=0),
            "shared": self.pool.head(self.user),
            "scope": self.pool.scope_for(self.user),
        }

    def _fn_desktop_fetch_resumes(self, p_ids: list[str]) -> list[dict[str, Any]]:
        assert len(p_ids) <= 25
        return [self._out(self.resumes[row_id], full=True) for row_id in p_ids if row_id in self.resumes]

    def _fn_desktop_claim_job(self, p_url_key: str, p_device: str) -> dict[str, Any]:
        job = next((row for row in self.saved_jobs.values() if row.get("urlKey") == p_url_key), None)
        if job is None:
            return {"ok": True, "reason": "unknown"}
        if job.get("deletedAt"):
            return {"ok": False, "reason": "removed"}
        holder = self.claims.get(p_url_key)
        if holder and holder[0] != p_device:
            return {"ok": False, "reason": "claimed"}
        self.claims[p_url_key] = (p_device, self.clock)
        return {"ok": True, "reason": "claimed_here"}

    def _fn_desktop_sync_exchange(
        self,
        p_push: dict[str, Any] | None = None,
        p_cursor: int = 0,
        p_shared_cursor: int = 0,
        p_shared_since: str | None = None,
        p_pull: bool = True,
    ) -> dict[str, Any]:
        push = p_push or {}
        resumes = push.get("generatedResumes") or []
        jobs = push.get("savedJobs") or []
        publish = push.get("publish") or []
        assert len(resumes) <= 50 and len(jobs) <= 50 and len(publish) <= 50
        assert len(json.dumps(push).encode()) < 2_000_000
        scope = self.pool.scope_for(self.user)
        if resumes or jobs:
            self.push_calls.append({"generatedResumes": resumes, "savedJobs": jobs})
        self.pull_calls.append({"cursor": p_cursor, "sharedCursor": p_shared_cursor, "since": p_shared_since})

        resume_results = [self._push_resume(row) for row in resumes]
        job_results = [self._push_job(row, scope) for row in jobs]
        published = self.pool.publish(publish, self.user)
        withdrawn = self._withdraw() if scope == "own" else 0

        if self.drop_next_response:
            self.drop_next_response = False
            raise OfflineError()

        changes: list[tuple[int, str, str]] = (
            [(row["_seq"], "resume", key) for key, row in self.resumes.items()]
            + [(row["_seq"], "job", key) for key, row in self.saved_jobs.items()]
            + [(seq, "tomb", key) for key, seq in self.tombstones.items()]
        )
        changes = sorted(item for item in changes if item[0] > p_cursor)
        page, more = changes[: self.page_size], len(changes) > self.page_size
        remote, deleted, removed = [], [], []
        for _seq, kind, key in page:
            if kind == "resume":
                remote.append(self._out(self.resumes[key], full=False))
            elif kind == "job":
                row = self.saved_jobs[key]
                if row.get("deletedAt"):
                    removed.append(
                        {
                            k: v
                            for k, v in {
                                "id": key,
                                "url": row.get("url"),
                                "urlKey": row.get("urlKey"),
                                "removedAt": row["deletedAt"],
                                "reason": row.get("attentionReason"),
                            }.items()
                            if v is not None
                        }
                    )
            else:
                deleted.append({"id": key, "deletedAt": "2026-10-02T00:00:00.000Z"})
        shared, shared_cursor, shared_more = self.pool.pull(p_shared_cursor, p_shared_since, self.user)
        return {
            "generatedResumes": resume_results,
            "savedJobs": job_results,
            "published": published,
            "withdrawn": withdrawn,
            "remoteResumes": remote,
            "deleted": deleted,
            "removedJobs": removed,
            "cursor": page[-1][0] if page else p_cursor,
            "more": more,
            "sharedJobs": shared,
            "sharedCursor": shared_cursor,
            "sharedMore": shared_more,
            "scope": scope,
        }

    # -- the push rules ------------------------------------------------------------------

    def _push_resume(self, row: dict[str, Any]) -> dict[str, Any]:
        row_id = row["id"]
        if row_id in self.reject:
            return {"id": row_id, "result": "rejected", "code": "invalid_row", "reason": self.reject[row_id]}
        if row_id in self.tombstones:
            return {"id": row_id, "result": "rejected", "code": "deleted_on_web", "reason": "deleted"}
        resume_json = row.get("resumeJson")
        if isinstance(resume_json, str):
            resume_json = json.loads(resume_json)
        row = {**row, "resumeJson": resume_json}
        existing = self.resumes.get(row_id)
        if existing is None:
            self.resumes[row_id] = {**row, "serverId": f"srv-{row_id[:8]}", "_seq": self._tick()}
            return {"id": row_id, "result": "created", "serverId": f"srv-{row_id[:8]}"}
        merged = {**existing, **{k: v for k, v in row.items() if k not in ("status", "statusChangedAt")}}
        if not merged.get("applyUrl"):
            merged["applyUrl"] = existing.get("applyUrl")
        if (row.get("statusChangedAt") or "") >= (existing.get("statusChangedAt") or ""):
            merged["status"], merged["statusChangedAt"] = row["status"], row.get("statusChangedAt")
        for key in ("appliedAt", "shortlistedAt", "rejectedAt"):
            values = [v for v in (existing.get(key), row.get(key)) if v]
            merged[key] = min(values) if values else None
        comparable = lambda item: {k: v for k, v in item.items() if not k.startswith("_")}  # noqa: E731
        if comparable(merged) == comparable(existing):
            return {"id": row_id, "result": "unchanged", "serverId": existing["serverId"]}
        merged["_seq"] = self._tick()
        self.resumes[row_id] = merged
        return {"id": row_id, "result": "updated", "serverId": existing["serverId"]}

    def _push_job(self, row: dict[str, Any], scope: str) -> dict[str, Any]:
        if not row.get("url") and row.get("sourceSite") != "manual":
            return {"id": row["id"], "result": "rejected", "code": "invalid_row", "reason": "url: required"}
        previous = self.saved_jobs.get(row["id"])
        if (
            previous is not None
            and scope == "own"
            and previous.get("deletedAt")
            and previous.get("attentionReason") == MARKER
            and not row.get("deletedAt")
        ):
            row = {**row, "deletedAt": previous["deletedAt"], "attentionReason": MARKER}
        plain = {k: v for k, v in (previous or {}).items() if not k.startswith("_")}
        unchanged = previous is not None and plain == row
        self.saved_jobs[row["id"]] = {**row, "_seq": previous["_seq"] if unchanged else self._tick()}
        return {"id": row["id"], "result": "created" if previous is None else ("unchanged" if unchanged else "updated")}

    def _withdraw(self) -> int:
        """Other profiles' jobs taken from the shared list leave a profile that may only see its own."""
        foreign = {(row["url"], row["foundAt"]) for row in self.pool.rows if row["_by"] != self.user}
        count = 0
        for row in self.saved_jobs.values():
            if not row.get("deletedAt") and (row.get("url"), row.get("createdAt")) in foreign:
                row.update(deletedAt="2026-10-31T00:00:00.000Z", attentionReason=MARKER, _seq=self._tick())
                count += 1
        return count

    @staticmethod
    def _out(row: dict[str, Any], *, full: bool) -> dict[str, Any]:
        item = {k: v for k, v in row.items() if not k.startswith("_")}
        if not full:
            item.pop("jdText", None)
            item.pop("resumeJson", None)
        return {k: v for k, v in item.items() if v is not None}

    # -- what a person does on the web page ---------------------------------------

    def web_set_status(self, row_id: str, status: str, at: str) -> None:
        row = self.resumes[row_id]
        row["status"], row["statusChangedAt"] = status, at
        if status in ("applied", "shortlisted", "rejected") and not row.get("appliedAt"):
            row["appliedAt"] = at
        if status == "shortlisted" and not row.get("shortlistedAt"):
            row["shortlistedAt"] = at
        if status == "rejected" and not row.get("rejectedAt"):
            row["rejectedAt"] = at
        row["_seq"] = self._tick()

    def web_delete(self, row_id: str) -> None:
        self.resumes.pop(row_id, None)
        self.tombstones[row_id] = self._tick()
