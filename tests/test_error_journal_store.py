import asyncio
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import pytest
from conftest import REPO_ROOT, SIGNING_SECRET, WORKER_TOKEN

from orchestrator.db import error_journal, queries
from orchestrator.error_reports import ErrorStage, build_report

_NOW = datetime.now(timezone.utc)
_SCOPE = {"producer": "reaper", "operation": "delete", "resource": "fixture-item"}


def _report(offset=0, *, stage=ErrorStage.REAPER, attempt=None):
    return build_report(
        reason_key="diagnostic.reaper",
        stage=stage,
        occurred_at=_NOW + timedelta(seconds=offset),
        attempt=attempt,
    )


async def test_terminal_insert_rolls_back_with_transition_and_deduplicates(db_conn):
    edition_id = uuid4()
    event_id = uuid4()
    transition = db_conn.transaction()
    await transition.start()
    try:
        assert await error_journal.record_terminal(
            db_conn,
            event_id=event_id,
            report=_report(attempt=2),
            edition_id=edition_id,
        )
    finally:
        await transition.rollback()

    edition_reports, _ = await error_journal.current_reports(
        db_conn, edition_ids=(edition_id,)
    )
    assert not edition_reports

    first = await error_journal.record_terminal(
        db_conn,
        event_id=event_id,
        report=_report(attempt=2),
        edition_id=edition_id,
    )
    duplicate = await error_journal.record_terminal(
        db_conn,
        event_id=event_id,
        report=_report(5, attempt=3),
        edition_id=edition_id,
    )
    assert first and duplicate is None
    stored = await db_conn.fetchrow(
        "SELECT * FROM error_incidents WHERE id = $1", first
    )
    assert stored["attempt"] == 2
    assert error_journal.read_report(stored) == _report(attempt=2)


async def test_recent_reports_outlive_jobs_and_return_latest_by_resource(db_conn):
    edition_id, legacy_id = uuid4(), uuid4()
    playlist_id = await queries.create_playlist(
        db_conn, "Journal fixture", f"journal-{uuid4().hex}"
    )
    job_id = await db_conn.fetchval(
        "INSERT INTO jobs (kind, playlist_id) VALUES ('playlist', $1) RETURNING id",
        playlist_id,
    )
    old_id = await error_journal.record_terminal(
        db_conn,
        event_id=uuid4(),
        report=_report(attempt=1),
        edition_id=edition_id,
    )
    new = _report(10, attempt=2)
    recent_id = await error_journal.record_terminal(
        db_conn,
        event_id=uuid4(),
        report=new,
        edition_id=edition_id,
    )
    playlist = _report(5, stage=ErrorStage.PLAYLIST)
    playlist_error_id = await error_journal.record_terminal(
        db_conn,
        event_id=job_id,
        report=playlist,
        playlist_id=playlist_id,
    )
    await db_conn.execute("DELETE FROM jobs WHERE id = $1", job_id)

    assert await error_journal.mark_read(db_conn, recent_id)
    first_read = await db_conn.fetchval(
        "SELECT read_at FROM error_incidents WHERE id = $1", recent_id
    )
    assert await error_journal.mark_read(db_conn, recent_id)
    assert (
        await db_conn.fetchval(
            "SELECT read_at FROM error_incidents WHERE id = $1", recent_id
        )
        == first_read
    )
    assert not await error_journal.mark_read(db_conn, uuid4())
    available = {old_id, recent_id, playlist_error_id}
    assert [
        row["id"]
        for row in await error_journal.recent(db_conn)
        if row["id"] in available
    ] == [playlist_error_id, old_id, recent_id]
    editions, playlists = await error_journal.current_reports(
        db_conn,
        edition_ids=(edition_id, legacy_id),
        playlist_ids=(playlist_id,),
    )
    assert editions == {edition_id: new}
    assert playlists == {playlist_id: playlist}


async def test_recovery_reopens_next_incident_and_deduplicates_delayed_events(db_conn):
    event_id = uuid4()
    failures_before = await error_journal.unread_count(db_conn)
    first = await error_journal.record_failure(
        db_conn, **_SCOPE, report=_report(), event_id=event_id
    )
    assert await error_journal.unread_count(db_conn) == failures_before + 1
    assert await error_journal.mark_read(db_conn, first)
    assert (
        await error_journal.record_failure(
            db_conn,
            **_SCOPE,
            report=_report(2),
            event_id=event_id,
        )
        is None
    )
    assert (
        await error_journal.record_failure(db_conn, **_SCOPE, report=_report(3))
        == first
    )
    assert await error_journal.unread_count(db_conn) == failures_before

    recovery_id = uuid4()
    assert (
        await error_journal.record_recovery(
            db_conn,
            **_SCOPE,
            occurred_at=_NOW + timedelta(seconds=5),
            event_id=recovery_id,
        )
        == 1
    )
    assert (
        await error_journal.record_failure(db_conn, **_SCOPE, report=_report(4)) is None
    )
    second = await error_journal.record_failure(db_conn, **_SCOPE, report=_report(6))
    assert second and second != first
    assert (
        await error_journal.record_recovery(
            db_conn,
            **_SCOPE,
            occurred_at=_NOW + timedelta(seconds=7),
            event_id=recovery_id,
        )
        == 0
    )
    assert await error_journal.unread_count(db_conn) == failures_before + 1
    records = {row["id"]: row for row in await error_journal.recent(db_conn)}
    assert records[first]["repeat_count"] == 2
    assert records[first]["first_at"] == _report().occurred_at
    assert records[first]["last_at"] == _report(3).occurred_at
    assert records[first]["recovered_at"] == _report(5).occurred_at
    assert records[second]["read_at"] is None


async def test_concurrent_repeats_keep_one_incident(migrated_db_url):
    scope = {**_SCOPE, "resource": str(uuid4())}
    first_conn = await asyncpg.connect(migrated_db_url)
    second_conn = await asyncpg.connect(migrated_db_url)
    try:
        earlier, later = await asyncio.wait_for(
            asyncio.gather(
                error_journal.record_failure(first_conn, **scope, report=_report()),
                error_journal.record_failure(second_conn, **scope, report=_report(4)),
            ),
            timeout=5,
        )
        assert earlier == later
        row = await first_conn.fetchrow(
            "SELECT * FROM error_incidents WHERE id = $1", earlier
        )
        assert row["repeat_count"] == 2
        assert row["first_at"] == _report().occurred_at
        assert row["last_at"] == _report(4).occurred_at
        assert error_journal.read_report(row) == _report(4)
    finally:
        await first_conn.execute(
            "DELETE FROM error_incidents WHERE resource = $1", scope["resource"]
        )
        await first_conn.close()
        await second_conn.close()


async def test_retention_keeps_recent_read_rows_and_old_open_incidents(db_conn):
    old = -(100 * 24 * 60 * 60)
    expired = await error_journal.record_terminal(
        db_conn, event_id=uuid4(), report=_report(old)
    )
    open_id = await error_journal.record_failure(db_conn, **_SCOPE, report=_report(old))
    recent = await error_journal.record_terminal(
        db_conn, event_id=uuid4(), report=_report()
    )
    await error_journal.mark_read(db_conn, recent)

    assert await error_journal.prune(db_conn) >= 1
    records = {row["id"] for row in await error_journal.recent(db_conn)}
    assert expired not in records
    assert {open_id, recent} <= records


def _migrate(url, action, revision):
    env = {
        **os.environ,
        "MYTUBE_DATABASE_URL": url,
        "MYTUBE_SECURE_LINK_SECRET": SIGNING_SECRET,
        "MYTUBE_S3_ENDPOINT": "http://storage:8333",
        "MYTUBE_S3_KEY": "test-key",
        "MYTUBE_S3_SECRET": "test-secret",
        "MYTUBE_PUBLIC_BASE_URL": "https://mytube.example",
        "MYTUBE_ADMIN_FQDN": "admin.example",
        "MYTUBE_WORKER_TOKEN": WORKER_TOKEN,
    }
    subprocess.run(
        [sys.executable, "-m", "alembic", action, revision],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize("old_revision", ["0008", "0009"])
async def test_0010_round_trip_leaves_legacy_jobs_intact(migrated_db_url, old_revision):
    server = await asyncpg.connect(migrated_db_url)
    name = f"journal_test_{uuid4().hex}"
    url = urlunsplit(urlsplit(migrated_db_url)._replace(path=f"/{name}"))
    await server.execute(f'CREATE DATABASE "{name}"')
    try:
        _migrate(url, "upgrade", old_revision)
        conn = await asyncpg.connect(url)
        try:
            playlist = await queries.create_playlist(
                conn, "Legacy fixture", "legacy-fixture"
            )
            await conn.execute(
                "INSERT INTO jobs(kind, status, playlist_id) VALUES ('playlist', 'failed', $1)",
                playlist,
            )
            _migrate(url, "upgrade", "head")
            assert await error_journal.unread_count(conn) == 0
            assert (
                await conn.fetchval("SELECT count(*) FROM jobs WHERE status = 'failed'")
                == 1
            )
            _migrate(url, "downgrade", old_revision)
            assert (
                await conn.fetchval("SELECT version_num FROM alembic_version")
                == old_revision
            )
            assert await conn.fetchval("SELECT to_regclass('error_incidents')") is None
            assert (
                await conn.fetchval("SELECT count(*) FROM jobs WHERE status = 'failed'")
                == 1
            )
            _migrate(url, "upgrade", "head")
            assert await error_journal.unread_count(conn) == 0
        finally:
            await conn.close()
    finally:
        await server.execute(f'DROP DATABASE "{name}"')
        await server.close()
