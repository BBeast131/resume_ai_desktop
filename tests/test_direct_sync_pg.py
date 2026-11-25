"""The sync engine against the REAL database functions, on a local Postgres.

Skipped unless a local Postgres and the web repo's `supabase` folder are
available:

    RAI_TEST_PG="host=/var/lib/postgresql/pgtest port=54329 user=postgres"
    RAI_SUPABASE_DIR=../resume_builder/supabase

The database is created from scratch (a Supabase stand-in, then every
migration), and each call runs the way Supabase's REST endpoint runs it: as
role `authenticated` with the caller's id in request.jwt.claim.sub.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.data.models import SavedJob
from app.data.store import SHARED_ACCESS_REMOVED
from app.data.types import utcnow
from app.sync.api_client import ApiError
from app.sync.engine import SyncEngine
from tests.factories import add_job, add_resume, make_store

psycopg = pytest.importorskip("psycopg")

DSN = os.environ.get("RAI_TEST_PG", "")
_default_dir = Path(__file__).resolve().parents[2] / "resume_builder" / "supabase"
SUPABASE_DIR = Path(os.environ.get("RAI_SUPABASE_DIR", str(_default_dir)))

pytestmark = pytest.mark.skipif(
    not DSN or not (SUPABASE_DIR / "migrations").is_dir(),
    reason="needs RAI_TEST_PG and the web repo's supabase folder",
)

DB_NAME = "rai_desktop_sync_test"


@pytest.fixture(scope="module")
def database() -> Any:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(f"drop database if exists {DB_NAME}")
        conn.execute(f"create database {DB_NAME}")
    conn = psycopg.connect(f"{DSN} dbname={DB_NAME}", autocommit=True)
    conn.execute((SUPABASE_DIR / "tests" / "00_supabase_stub.sql").read_text(encoding="utf-8"))
    for path in sorted((SUPABASE_DIR / "migrations").glob("*.sql")):
        conn.execute(path.read_text(encoding="utf-8"))
    yield conn
    conn.close()


class PgRpc:
    """Calls public.<function> the way Supabase's REST endpoint does."""

    def __init__(self, conn: Any, user: str) -> None:
        self.conn = conn
        self.user = user
        self.calls: list[str] = []
        self._types: dict[str, dict[str, str]] = {}

    def _arg_types(self, function: str) -> dict[str, str]:
        if function not in self._types:
            row = self.conn.execute(
                "select proargnames, oidvectortypes(proargtypes) from pg_proc "
                "where proname = %s and pronamespace = 'public'::regnamespace",
                (function,),
            ).fetchone()
            names = row[0] or []
            types = [part.strip() for part in row[1].split(",")] if row[1] else []
            self._types[function] = dict(zip(names, types, strict=False))
        return self._types[function]

    async def call(self, function: str, **args: Any) -> Any:
        self.calls.append(function)
        types = self._arg_types(function)
        params = {}
        parts = []
        for key, value in json.loads(json.dumps(args)).items():
            kind = types[key]
            parts.append(f"{key} => %({key})s::{kind}")
            params[key] = json.dumps(value) if kind == "jsonb" and value is not None else value
        try:
            with self.conn.transaction():
                with self.conn.cursor() as cur:
                    cur.execute("set local role authenticated")
                    cur.execute("select set_config('request.jwt.claim.sub', %s, true)", (self.user,))
                    cur.execute(f"select public.{function}({', '.join(parts)})", params)
                    return cur.fetchone()[0]
        except psycopg.Error as error:
            raise ApiError("database error", getattr(error, "sqlstate", "") or "DB", 400) from error


def make_user(conn: Any, name: str) -> str:
    uid = str(uuid.uuid4())
    conn.execute(
        "insert into auth.users (id, email, raw_user_meta_data) values (%s, %s, %s)",
        (uid, f"{name}-{uid[:6]}@example.com", json.dumps({"full_name": name.title()})),
    )
    return uid


def settle(conn: Any) -> None:
    """Make every change older than the functions' settle window."""
    conn.execute("set session_replication_role = replica")
    for table in ("applications", "desktop_saved_jobs", "desktop_tombstones"):
        conn.execute(f"update public.{table} set change_at = change_at - interval '1 minute'")
    conn.execute("update public.public_jobs set created_at = created_at - interval '1 minute'")
    conn.execute("set session_replication_role = origin")


def pc(tmp_path: Path, conn: Any, user: str, name: str) -> tuple[Any, SyncEngine, PgRpc]:
    store = make_store(tmp_path / name, user)
    rpc = PgRpc(conn, user)
    return store, SyncEngine(store, rpc, device_id=name), rpc


async def test_two_pcs_on_one_profile_share_resumes_removals_and_statuses(tmp_path, database):
    user = make_user(database, "anna")
    first, first_sync, _ = pc(tmp_path, database, user, "pc-1")
    second, second_sync, second_rpc = pc(tmp_path, database, user, "pc-2")

    job = add_job(first, 1).job
    resume = add_resume(first, 1, saved_job_id=job.id)
    status = await first_sync.sync()
    assert status.phase == "idle" and status.pending == 0, status.last_error

    settle(database)
    await second_sync.sync()
    copy = second.get_resume(resume.id)
    # Text is stored trimmed, as the web app always did.
    assert (
        copy is not None
        and copy.jd_text == resume.jd_text.strip()
        and json.loads(copy.resume_json) == json.loads(resume.resume_json)
    )
    assert "desktop_fetch_resumes" in second_rpc.calls  # it came slim, then in full

    # A status set on the second PC reaches the first.
    second.set_status(resume.id, "applied")
    await second_sync.sync()
    settle(database)
    await first_sync.sync()
    assert first.get_resume(resume.id).status == "applied"

    # Nothing new anywhere: one tiny request.
    settle(database)
    await first_sync.sync()
    await first_sync.sync()
    assert first_sync.last_requests == 1


async def test_a_job_on_both_pcs_is_claimed_by_one(tmp_path, database):
    user = make_user(database, "carl")
    first, first_sync, _ = pc(tmp_path, database, user, "pc-1")
    second, second_sync, _ = pc(tmp_path, database, user, "pc-2")
    job = add_job(first, 7).job
    add_job(second, 7)
    await first_sync.sync()
    assert await first_sync.claim(job.url_key) == "ok"
    assert await second_sync.claim(job.url_key) == "claimed"
    first.remove_saved_jobs([job.id])
    await first_sync.sync()
    assert await second_sync.claim(job.url_key) == "removed"


async def test_a_job_typed_in_by_hand_syncs_without_a_link(tmp_path, database):
    user = make_user(database, "dina")
    store, sync, _ = pc(tmp_path, database, user, "pc-1")
    manual_key = f"manual:{uuid.uuid4()}"
    job = store.add_saved_job(
        url="", url_key=manual_key, source_site="manual", role="Engineer", company="Acme", jd_text="x" * 200
    ).job
    resume = add_resume(store, 3, jd_url="", url_key=manual_key)
    status = await sync.sync()
    assert status.pending == 0 and status.rejected == 0, status.last_error
    rows = database.execute(
        "select url, source_site from public.desktop_saved_jobs where client_id = %s", (job.id,)
    ).fetchall()
    assert rows == [(None, "manual")]
    assert database.execute("select jd_url from public.applications where client_id = %s", (resume.id,)).fetchall() == [
        (None,)
    ]
    assert (
        database.execute("select count(*) from public.public_jobs where url_key = %s", (manual_key,)).fetchone()[0] == 0
    )


async def test_approval_controls_what_another_profile_receives(tmp_path, database):
    anna = make_user(database, "erin")
    bob = make_user(database, "fred")
    anna_store, anna_sync, _ = pc(tmp_path, database, anna, "anna-pc")
    bob_store, bob_sync, _ = pc(tmp_path, database, bob, "bob-pc")

    found = utcnow() - timedelta(days=1)
    add_job(anna_store, 21, now=found)
    await anna_sync.sync()
    settle(database)

    # Not approved: Anna's find never arrives.
    mine = add_job(bob_store, 22, now=found).job
    await bob_sync.sync()
    assert [job.url_key for job in bob_store.list_saved_jobs()] == [mine.url_key]

    # Approved: it arrives.
    database.execute("insert into public.shared_jobs_access (user_id) values (%s)", (bob,))
    settle(database)
    await bob_sync.sync()
    assert {mine.url_key, "jobright.ai/jobs/info/21"} <= {job.url_key for job in bob_store.list_saved_jobs()}

    # Revoked: it leaves at the next sync, marked so it comes back on approval.
    database.execute("delete from public.shared_jobs_access where user_id = %s", (bob,))
    await bob_sync.sync()
    settle(database)
    await bob_sync.sync()
    assert [job.url_key for job in bob_store.list_saved_jobs()] == [mine.url_key]  # only his own find stays
    with bob_store.database.session() as session:
        row = session.scalar(select(SavedJob).where(SavedJob.url_key == "jobright.ai/jobs/info/21"))
        assert row is not None and row.deleted_at is not None and row.attention_reason == SHARED_ACCESS_REMOVED

    database.execute("insert into public.shared_jobs_access (user_id) values (%s)", (bob,))
    settle(database)
    await bob_sync.sync()
    assert "jobright.ai/jobs/info/21" in {job.url_key for job in bob_store.list_saved_jobs()}


async def test_skip_reasons_reach_the_web_and_an_older_build_keeps_them(tmp_path, database):
    user = make_user(database, "gina")
    store, sync, rpc = pc(tmp_path, database, user, "pc-1")
    job = add_job(store, 21).job
    store.skip_saved_job(job.id, reason="chatgpt_failed", label="ChatGPT did not answer")
    status = await sync.sync()
    assert status.pending == 0, status.last_error
    row = database.execute(
        "select skip_reason, deleted_at from public.desktop_saved_jobs where client_id = %s", (job.id,)
    ).fetchone()
    assert row == ("ChatGPT did not answer", None)

    # An older desktop build sends the job without the field: the reason stays.
    payload = {
        "id": job.id,
        "sourceSite": "jobright",
        "url": job.url,
        "urlKey": job.url_key,
        "role": "Engineer 21 (renamed)",
        "company": job.company,
        "createdAt": "2026-10-01T00:00:00Z",
    }
    await rpc.call("desktop_sync_exchange", p_push={"savedJobs": [payload]}, p_pull=False)
    assert database.execute(
        "select skip_reason, role from public.desktop_saved_jobs where client_id = %s", (job.id,)
    ).fetchone() == ("ChatGPT did not answer", "Engineer 21 (renamed)")


async def test_a_job_added_on_the_web_reaches_the_desktop_and_a_web_removal_takes_it_out(tmp_path, database):
    user = make_user(database, "hugo")
    store, sync, _ = pc(tmp_path, database, user, "pc-1")
    await sync.sync()
    # What the web app's Add job / Bulk add writes: the job on the shared list, found by this profile.
    key = "greenhouse:acme:991"
    database.execute(
        "insert into public.public_jobs (url_key, url, source_site, role, company, jd_text, found_at, found_by) "
        "values (%s, %s, 'other', 'Data Engineer', 'Acme', %s, now(), %s)",
        (key, "https://boards.greenhouse.io/acme/jobs/991", "Build pipelines. " * 20, user),
    )
    settle(database)
    await sync.sync()
    saved = [job for job in store.list_saved_jobs() if job.url_key == key]
    assert len(saved) == 1 and saved[0].company == "Acme" and saved[0].jd_text

    # Removed on the web: this profile's copies are marked removed; the PC takes it out.
    database.execute(
        "update public.desktop_saved_jobs set deleted_at = now() where user_id = %s and url_key = %s", (user, key)
    )
    settle(database)
    await sync.sync()
    assert [job for job in store.list_saved_jobs() if job.url_key == key] == []


def _web_add(database: Any, key: str, url: str, user: str) -> None:
    database.execute(
        "insert into public.public_jobs (url_key, url, source_site, role, company, jd_text, found_at, found_by) "
        "values (%s, %s, 'other', 'Platform Engineer', 'Globex', %s, now(), %s)",
        (key, url, "Run the platform. " * 20, user),
    )


async def test_a_web_removal_before_the_pc_took_the_job_is_for_that_profile_only(tmp_path, database):
    anna = make_user(database, "ivy")
    bob = make_user(database, "jack")
    database.execute("insert into public.shared_jobs_access (user_id) values (%s)", (bob,))
    anna_store, anna_sync, _ = pc(tmp_path, database, anna, "ivy-pc")
    bob_store, bob_sync, _ = pc(tmp_path, database, bob, "jack-pc")
    await anna_sync.sync()
    await bob_sync.sync()

    key, url = "greenhouse:globex:4242", "https://boards.greenhouse.io/globex/jobs/4242"
    _web_add(database, key, url, anna)
    # Removed on the web before Anna's PC synced: the web app keeps the shared row and writes a
    # removed copy for Anna only.
    database.execute(
        "insert into public.desktop_saved_jobs (user_id, client_id, source_site, url, url_key, role, company, "
        "created_at, deleted_at) values (%s, %s, 'other', %s, %s, 'Platform Engineer', 'Globex', now(), now())",
        (anna, str(uuid.uuid4()), url, key),
    )
    settle(database)
    await anna_sync.sync()
    await bob_sync.sync()
    assert [job for job in anna_store.list_saved_jobs() if job.url_key == key] == []  # not handed back
    assert [job.url_key for job in bob_store.list_saved_jobs() if job.url_key == key] == [key]  # others keep it
    assert database.execute("select count(*) from public.public_jobs where url_key = %s", (key,)).fetchone()[0] == 1

    # Nothing new: Anna's bookmark moved past the removed job, so the next sync is one small request.
    settle(database)
    await anna_sync.sync()
    await anna_sync.sync()
    assert anna_sync.last_requests == 1
