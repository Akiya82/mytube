"""Transfer definitive background operation outcomes to the error journal."""

import asyncio
import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from threading import Lock
from uuid import UUID, uuid4

import asyncpg

from orchestrator.db import error_journal
from orchestrator.error_reports import ErrorStage, build_report

logger = logging.getLogger(__name__)

_MAX_PENDING = 256
_WRITE_TIMEOUT_SECONDS = 5


class Operation(StrEnum):
    STORAGE_LIST = "list_objects"
    DELETE_TITLE = "delete_title"
    DELETE_EPISODE = "delete_episode"
    DELETE_EDITION = "delete_edition"
    DELETE_PLAYLIST = "delete_playlist"
    DELETE_SUPERSEDED_ARTIFACT = "delete_superseded_artifact"


class LogImportOperation(StrEnum):
    READ = "read"
    PARSE = "parse"
    PERSIST = "persist"


@dataclass(frozen=True)
class _Outcome:
    operation: Operation
    resource: str
    succeeded: bool
    occurred_at: datetime
    event_id: UUID


# The listing runs in a worker thread. The reaper drains this process-local
# queue without involving S3 or causing requests to wait on journal writes.
_pending: deque[_Outcome] = deque(maxlen=_MAX_PENDING)
_pending_lock = Lock()


def observe(
    operation: Operation, *, succeeded: bool, resource: UUID | None = None
) -> None:
    """Queue only the typed operation outcome. No upstream text is accepted."""
    with _pending_lock:
        _pending.append(
            _Outcome(
                operation,
                str(resource) if resource is not None else "configured_bucket",
                succeeded,
                datetime.now(timezone.utc),
                uuid4(),
            )
        )


async def _write_outcome(conn: asyncpg.Connection, outcome: _Outcome) -> None:
    stage = (
        ErrorStage.STORAGE
        if outcome.operation is Operation.STORAGE_LIST
        else ErrorStage.REAPER
    )
    scope = {
        "producer": stage.value,
        "operation": outcome.operation.value,
        "resource": outcome.resource,
        "event_id": outcome.event_id,
    }
    if outcome.succeeded:
        await error_journal.record_recovery(
            conn, occurred_at=outcome.occurred_at, **scope
        )
    else:
        report = build_report(
            reason_key=f"diagnostic.{stage.value}",
            stage=stage,
            occurred_at=outcome.occurred_at,
        )
        await error_journal.record_failure(conn, report=report, **scope)


async def flush_pending(pool: asyncpg.Pool) -> None:
    """Retry queued outcomes in order and prune closed incidents in bounded batches."""
    try:
        async with asyncio.timeout(_WRITE_TIMEOUT_SECONDS):
            async with pool.acquire() as conn:
                for _ in range(_MAX_PENDING):
                    with _pending_lock:
                        if not _pending:
                            break
                        outcome = _pending.popleft()
                    try:
                        await _write_outcome(conn, outcome)
                    except BaseException:
                        # The DB may have committed just before cancellation
                        # or a disconnect. Reuse the event ID when retrying.
                        with _pending_lock:
                            _pending.appendleft(outcome)
                        raise
                await error_journal.prune(conn)
    except Exception:
        logger.warning("Background diagnostics could not be written this cycle")


def _import_scope(
    source_id: UUID, operation: LogImportOperation, event_id: UUID
) -> dict[str, str | UUID]:
    if not isinstance(source_id, UUID) or not isinstance(event_id, UUID):
        raise TypeError("Log import source and outcome require stable UUIDs")
    return {
        "producer": ErrorStage.LOG_IMPORT.value,
        "operation": LogImportOperation(operation).value,
        "resource": str(source_id),
        "event_id": event_id,
    }


async def record_log_import_failure(
    conn: asyncpg.Connection,
    *,
    source_id: UUID,
    operation: LogImportOperation,
    event_id: UUID,
    occurred_at: datetime,
) -> UUID | None:
    """Record a definitive failed import attempt. Reuse its ID on redelivery."""
    scope = _import_scope(source_id, operation, event_id)
    report = build_report(
        reason_key="diagnostic.log_import",
        stage=ErrorStage.LOG_IMPORT,
        occurred_at=occurred_at,
    )
    return await error_journal.record_failure(conn, report=report, **scope)


async def record_log_import_recovery(
    conn: asyncpg.Connection,
    *,
    source_id: UUID,
    operation: LogImportOperation,
    event_id: UUID,
    occurred_at: datetime,
) -> int:
    """Close the incident after successful completion of the same operation."""
    scope = _import_scope(source_id, operation, event_id)
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        raise ValueError("Log import outcome time must be timezone aware")
    return await error_journal.record_recovery(conn, occurred_at=occurred_at, **scope)
