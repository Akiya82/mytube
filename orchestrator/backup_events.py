"""Drain trusted backup outcomes from the operator-owned local spool."""

import asyncio
import errno
import fcntl
import heapq
import json
import logging
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import asyncpg

from orchestrator.db import error_journal
from orchestrator.error_reports import ErrorStage, build_report

_EVENT_DIR = Path("/var/lib/mytube/backup-events")
_MAX_RECORD_BYTES = 512
_BATCH_SIZE = 32
_POLL_SECONDS = 5
_WRITE_TIMEOUT_SECONDS = 10
_FILENAME = re.compile(r"([0-9]{10})\.([0-9]{6})-([0-9a-f-]{36})\.json")
_PRODUCER = "backup"
_OPERATION = "database_dump"
_RESOURCE = "configured_database"
logger = logging.getLogger(__name__)


class _InvalidOutcome(ValueError):
    """The published file cannot be interpreted as a typed outcome."""


@dataclass(frozen=True)
class _Outcome:
    event_id: UUID
    occurred_at: datetime
    succeeded: bool


def _unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise _InvalidOutcome()
    return record


def _read_outcome(directory: int, name: str) -> _Outcome:
    match = _FILENAME.fullmatch(name)
    if match is None:
        raise _InvalidOutcome()
    seconds, microseconds, identifier = match.groups()

    published = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(published.st_mode) or published.st_size > _MAX_RECORD_BYTES:
        raise _InvalidOutcome()
    try:
        descriptor = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _InvalidOutcome() from None
        raise
    with os.fdopen(descriptor, "rb") as event_file:
        file_stat = os.fstat(event_file.fileno())
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > _MAX_RECORD_BYTES:
            raise _InvalidOutcome()
        payload = event_file.read(_MAX_RECORD_BYTES + 1)
    if len(payload) > _MAX_RECORD_BYTES:
        raise _InvalidOutcome()

    try:
        event_id = UUID(identifier)
        record = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_fields)
    except ValueError:
        raise _InvalidOutcome() from None
    if (
        event_id.version != 4
        or str(event_id) != identifier
        or not isinstance(record, dict)
    ):
        raise _InvalidOutcome()
    outcome = record.get("outcome")
    if outcome not in ("succeeded", "failed"):
        raise _InvalidOutcome()
    succeeded = outcome == "succeeded"
    expected = {
        "version": 1,
        "id": identifier,
        "operation": _OPERATION,
        "outcome": outcome,
        "reason": "completed" if succeeded else "backup_failed",
        "occurred_at": f"{seconds}.{microseconds}",
    }
    if record != expected or type(record["version"]) is not int:
        raise _InvalidOutcome()
    timestamp = datetime.fromtimestamp(int(seconds), tz=timezone.utc)
    return _Outcome(
        event_id, timestamp.replace(microsecond=int(microseconds)), succeeded
    )


def _acknowledge(directory: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        pass  # Another consumer may have acknowledged the same event.


async def _write_outcome(pool: asyncpg.Pool, outcome: _Outcome) -> None:
    scope = {
        "producer": _PRODUCER,
        "operation": _OPERATION,
        "resource": _RESOURCE,
        "event_id": outcome.event_id,
    }
    async with pool.acquire() as conn:
        async with conn.transaction():
            if outcome.succeeded:
                await error_journal.record_recovery(
                    conn, occurred_at=outcome.occurred_at, **scope
                )
            else:
                report = build_report(
                    reason_key="diagnostic.backup",
                    stage=ErrorStage.BACKUP,
                    occurred_at=outcome.occurred_at,
                )
                await error_journal.record_failure(conn, report=report, **scope)


def _pending_names(directory: int) -> list[str]:
    try:
        lock = os.open(".producer.lock", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        return []
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        # Snapshot publication order before making any database calls. A
        # producer may publish again as soon as the directory is scanned.
        with os.scandir(directory) as entries:
            return heapq.nsmallest(
                _BATCH_SIZE,
                (
                    entry.name
                    for entry in entries
                    if entry.name.endswith(".json")
                    and not entry.is_dir(follow_symlinks=False)
                ),
            )
    finally:
        os.close(lock)


async def consume_backup_events(pool: asyncpg.Pool, spool: Path) -> None:
    """Process a bounded batch and acknowledge each event after its commit."""
    try:
        directory = os.open(spool, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    try:
        for name in _pending_names(directory):
            try:
                outcome = _read_outcome(directory, name)
            except FileNotFoundError:
                continue
            except _InvalidOutcome:
                logger.warning("Discarded an invalid backup outcome")
            else:
                await _write_outcome(pool, outcome)
            _acknowledge(directory, name)
    finally:
        os.close(directory)


async def run_backup_event_consumer(
    pool: asyncpg.Pool, spool: Path = _EVENT_DIR
) -> None:
    while True:
        try:
            async with asyncio.timeout(_WRITE_TIMEOUT_SECONDS):
                await consume_backup_events(pool, spool)
        except Exception:
            logger.warning("Could not process backup outcomes; will retry")
        await asyncio.sleep(_POLL_SECONDS)
