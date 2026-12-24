import asyncio
import fcntl
import gzip
import json
import os
import stat
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from orchestrator import backup_events, main
from orchestrator.db import error_journal

_BACKUP_SCRIPT = Path(__file__).resolve().parents[1] / "backup" / "backup.sh"


@pytest.fixture
def backup_fixture(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("dumps", "events"):
        (tmp_path / name).mkdir()
    scripts = {
        "pg_dump": """#!/bin/sh
printf 'select 1;\n'
if [ "${FAIL_DUMP:-}" = "1" ] || [ -f /fixture/fail-next ]; then
    echo diagnostic-secret-canary >&2
    exit 42
fi
""",
        "sleep": """#!/bin/sh
test "$1" = 86400 || exit 98
test ! -e /fixture/fail-next || exit 23
touch /fixture/fail-next
""",
    }
    for name, script in scripts.items():
        path = bin_dir / name
        path.write_text(script)
        path.chmod(0o755)
    return tmp_path


def _run_producer(fixture, *args, fail=False):
    return subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            # Keep bind-mounted events readable by the host pytest process
            # on a native Linux runner. The reader below has a separate UID.
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--mount",
            f"type=bind,source={fixture},target=/fixture",
            "--mount",
            f"type=bind,source={_BACKUP_SCRIPT},target=/backup.sh,readonly",
            "-e",
            "MYTUBE_DATABASE_URL=postgresql://test:test@db/test",
            "-e",
            "MYTUBE_BACKUP_DIR=/fixture/dumps",
            "-e",
            "MYTUBE_BACKUP_EVENTS_DIR=/fixture/events",
            "-e",
            f"MYTUBE_BACKUP_EVENTS_GID={os.getgid()}",
            "-e",
            f"FAIL_DUMP={int(fail)}",
            "--entrypoint",
            "sh",
            "postgres:16-alpine",
            "-c",
            'export PATH="/fixture/bin:$PATH"; exec bash /backup.sh "$@"',
            "backup",
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )


def _read_events(fixture):
    events = []
    for path in sorted((fixture / "events").glob("*.json")):
        raw = path.read_text()
        assert len(raw) < 512
        assert "diagnostic-secret-canary" not in raw
        assert "/fixture" not in raw
        assert "postgresql://" not in raw
        event = json.loads(raw)
        assert event["id"] == str(UUID(event["id"]))
        assert event["operation"] == "database_dump"
        assert path.name == f"{event['occurred_at']}-{event['id']}.json"
        events.append(event)
    return events


@pytest.mark.integration
def test_producer_one_shot_keeps_outcomes_until_consumer_starts(backup_fixture):
    dumps = backup_fixture / "dumps"
    expired = dumps / "mytube-expired.sql.gz"
    expired.touch()
    old_time = time.time() - 10 * 86400
    os.utime(expired, (old_time, old_time))

    succeeded = _run_producer(backup_fixture, "--once")
    assert succeeded.returncode == 0, succeeded.stderr
    failed = _run_producer(backup_fixture, "--once", fail=True)
    assert failed.returncode == 1, failed.stderr
    assert "diagnostic-secret-canary" not in failed.stderr

    [dump] = dumps.iterdir()
    assert dump.name.endswith(".sql.gz")
    assert stat.S_IMODE(dump.stat().st_mode) == 0o644
    assert gzip.decompress(dump.read_bytes()) == b"select 1;\n"
    outcomes = _read_events(backup_fixture)
    assert [(event["outcome"], event["reason"]) for event in outcomes] == [
        ("succeeded", "completed"),
        ("failed", "backup_failed"),
    ]
    assert outcomes[0]["id"] != outcomes[1]["id"]
    assert not (backup_fixture / "events" / ".pending").exists()

    # Check that the non-root API identity can read and remove the event
    # files. It has access to the named spool alone, away from the dumps.
    acknowledged = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--mount",
            f"type=bind,source={backup_fixture / 'events'},target=/events",
            "--user",
            f"{10002 if os.getuid() == 10001 else 10001}:{os.getgid()}",
            "--entrypoint",
            "sh",
            "postgres:16-alpine",
            "-c",
            'flock -s /events/.producer.lock -c "cat /events/*.json >/dev/null && rm /events/*.json"',
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert acknowledged.returncode == 0, acknowledged.stderr
    assert _read_events(backup_fixture) == []


@pytest.mark.integration
def test_producer_reports_both_outcomes_in_scheduled_loop(backup_fixture):
    result = _run_producer(backup_fixture)
    assert result.returncode == 23, result.stderr
    assert "run failed, will retry after the usual interval" in result.stderr
    assert [event["outcome"] for event in _read_events(backup_fixture)] == [
        "succeeded",
        "failed",
    ]


@pytest.mark.integration
def test_producer_preserves_backlog_and_backup_status_when_spool_is_full(
    backup_fixture,
):
    spool = backup_fixture / "events"
    for index in range(256):
        (spool / f"old-{index}.json").write_text("pending")
    result = _run_producer(backup_fixture, "--once")
    assert result.returncode == 0, result.stderr
    assert "could not publish the backup outcome" in result.stderr
    assert len(list(spool.glob("*.json"))) == 256
    assert len(list((backup_fixture / "dumps").glob("*.sql.gz"))) == 1


@pytest.fixture
async def backup_pool(app_pool):
    yield app_pool
    async with app_pool.acquire() as conn:
        await conn.execute("DELETE FROM error_incidents WHERE producer = 'backup'")
        await conn.execute(
            "DELETE FROM error_producer_events WHERE producer = 'backup'"
        )


async def _backup_incidents(conn):
    return [
        row for row in await error_journal.recent(conn) if row["producer"] == "backup"
    ]


@pytest.mark.integration
async def test_consumer_replays_committed_outcomes_and_keeps_recurrence(
    backup_pool, backup_fixture, monkeypatch
):
    spool = backup_fixture / "events"
    first = _run_producer(backup_fixture, "--once", fail=True)
    assert first.returncode == 1, first.stderr

    def interrupt_ack(*args):
        raise PermissionError("interrupted before acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(backup_events, "_acknowledge", interrupt_ack)
        with pytest.raises(PermissionError):
            await backup_events.consume_backup_events(backup_pool, spool)
    [original_file] = list(spool.glob("*.json"))
    async with backup_pool.acquire() as conn:
        [original] = await _backup_incidents(conn)
        assert original["repeat_count"] == 1
        assert await error_journal.mark_read(conn, original["id"])

    await backup_events.consume_backup_events(backup_pool, spool)
    assert not original_file.exists()

    for should_fail in (True, False, True):
        result = _run_producer(backup_fixture, "--once", fail=should_fail)
        assert result.returncode == int(should_fail), result.stderr
    await backup_events.consume_backup_events(backup_pool, spool)

    async with backup_pool.acquire() as conn:
        [new, recovered] = await _backup_incidents(conn)
        assert recovered["id"] == original["id"]
        assert recovered["read_at"] is not None
        assert recovered["recovered_at"] >= recovered["last_at"]
        assert recovered["repeat_count"] == 2
        assert new["id"] != original["id"]
        assert new["read_at"] is None
        assert new["recovered_at"] is None
        assert new["repeat_count"] == 1
        report_text = error_journal.read_report(new).render()
        assert "Backup failed." in report_text
        assert "diagnostic-secret-canary" not in report_text
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM error_producer_events WHERE producer = 'backup'"
            )
            == 4
        )
    assert list(spool.glob("*.json")) == []


@pytest.mark.integration
async def test_consumer_leaves_spool_intact_on_failed_transaction(
    backup_pool, backup_fixture, monkeypatch
):
    result = _run_producer(backup_fixture, "--once", fail=True)
    assert result.returncode == 1, result.stderr
    spool = backup_fixture / "events"
    record_failure = error_journal.record_failure

    async def fail_before_commit(*args, **kwargs):
        await record_failure(*args, **kwargs)
        raise RuntimeError("could not commit")

    with monkeypatch.context() as patch:
        patch.setattr(error_journal, "record_failure", fail_before_commit)
        with pytest.raises(RuntimeError, match="could not commit"):
            await backup_events.consume_backup_events(backup_pool, spool)

    assert len(list(spool.glob("*.json"))) == 1
    async with backup_pool.acquire() as conn:
        assert await _backup_incidents(conn) == []
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM error_producer_events WHERE producer = 'backup'"
            )
            == 0
        )
    await backup_events.consume_backup_events(backup_pool, spool)
    assert list(spool.glob("*.json")) == []


def _write_event(spool, seconds, succeeded=True):
    identifier = str(uuid4())
    occurred_at = f"{seconds}.000000"
    path = spool / f"{occurred_at}-{identifier}.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "id": identifier,
                "operation": "database_dump",
                "outcome": "succeeded" if succeeded else "failed",
                "reason": "completed" if succeeded else "backup_failed",
                "occurred_at": occurred_at,
            }
        )
    )
    return path


async def test_consumer_discards_invalid_records_in_bounded_batches(
    tmp_path, monkeypatch, caplog
):
    outside = tmp_path / "outside"
    outside.write_text("outside-secret-canary")
    spool = tmp_path / "spool"
    spool.mkdir()
    lock = spool / ".producer.lock"
    lock.touch()
    later = _write_event(spool, 1700000006)
    first = _write_event(spool, 1700000003, succeeded=False)
    big = _write_event(spool, 1700000000)
    big.write_bytes(b"x" * 513)
    symlink = spool / f"1700000001.000000-{uuid4()}.json"
    symlink.symlink_to(outside)
    duplicate = _write_event(spool, 1700000002)
    duplicate.write_text('{"version": 1,' + duplicate.read_text()[1:])
    extra_field = _write_event(spool, 1700000004)
    extra_field.write_text(extra_field.read_text()[:-1] + ', "raw": "private-canary"}')
    pending = spool / ".pending"
    pending.write_text("partial")

    writes = []

    async def write(pool, outcome):
        writes.append((outcome.occurred_at.timestamp(), outcome.succeeded))

    monkeypatch.setattr(backup_events, "_write_outcome", write)
    monkeypatch.setattr(backup_events, "_BATCH_SIZE", 4)
    with lock.open("rb") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        await backup_events.consume_backup_events(object(), spool)
        assert writes == [] and first.exists()
    await backup_events.consume_backup_events(object(), spool)
    assert writes == [(1700000003, False)]
    assert not any(path.exists() for path in (big, symlink, duplicate, first))
    assert extra_field.exists() and later.exists()
    await backup_events.consume_backup_events(object(), spool)
    assert writes == [(1700000003, False), (1700000006, True)]
    assert set(spool.iterdir()) == {lock, pending}
    assert outside.read_text() == "outside-secret-canary"
    assert "private-canary" not in caplog.text


async def test_lifespan_cancels_backup_consumer_before_closing_database(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield object()

        async def close(self):
            assert cancelled.is_set()

    async def create_pool():
        return Pool()

    async def operator_exists(conn):
        return True

    async def background_task(*args, **kwargs):
        await asyncio.Future()

    async def consume(pool):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(main, "create_pool", create_pool)
    monkeypatch.setattr(main.queries, "operator_exists", operator_exists)
    monkeypatch.setattr(main, "_clear_stale_scratch_files", lambda path: None)
    monkeypatch.setattr(main, "get_settings", lambda: SimpleNamespace(work_dir="/work"))
    monkeypatch.setattr(main, "run_add_consumer", background_task)
    monkeypatch.setattr(main, "run_playlist_consumer", background_task)
    monkeypatch.setattr(main, "run_reaper", background_task)
    monkeypatch.setattr(main, "run_backup_event_consumer", consume)
    async with main.lifespan(SimpleNamespace(state=SimpleNamespace())):
        await asyncio.wait_for(started.wait(), timeout=1)
    assert cancelled.is_set()
