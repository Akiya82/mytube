import gzip
import json
import os
from pathlib import Path
import subprocess
import time
from uuid import UUID

import pytest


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
            "docker", "run", "--rm", "--network", "none",
            "--mount", f"type=bind,source={fixture},target=/fixture",
            "--mount", f"type=bind,source={_BACKUP_SCRIPT},target=/backup.sh,readonly",
            "-e", "MYTUBE_DATABASE_URL=postgresql://test:test@db/test",
            "-e", "MYTUBE_BACKUP_DIR=/fixture/dumps",
            "-e", "MYTUBE_BACKUP_EVENTS_DIR=/fixture/events",
            "-e", "MYTUBE_BACKUP_EVENTS_GID=10001",
            "-e", f"FAIL_DUMP={int(fail)}",
            "--entrypoint", "sh", "postgres:16-alpine",
            "-c", 'export PATH="/fixture/bin:$PATH"; exec bash /backup.sh "$@"',
            "backup", *args,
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
            "docker", "run", "--rm", "--network", "none",
            "--mount", f"type=bind,source={backup_fixture / 'events'},target=/events",
            "--user", "10001:10001", "--entrypoint", "sh", "postgres:16-alpine",
            "-c", "cat /events/*.json >/dev/null && rm /events/*.json",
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
        "succeeded", "failed"
    ]


@pytest.mark.integration
def test_producer_preserves_backlog_and_backup_status_when_spool_is_full(backup_fixture):
    spool = backup_fixture / "events"
    for index in range(256):
        (spool / f"old-{index}.json").write_text("pending")
    result = _run_producer(backup_fixture, "--once")
    assert result.returncode == 0, result.stderr
    assert "could not publish the backup outcome" in result.stderr
    assert len(list(spool.glob("*.json"))) == 256
    assert len(list((backup_fixture / "dumps").glob("*.sql.gz"))) == 1
