import asyncio
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from orchestrator import diagnostic_events
from orchestrator.db import error_journal
from orchestrator.diagnostic_events import LogImportOperation, Operation


@pytest.fixture
def importer(db_conn):
    """Exercise recurrence through the log import entry points."""
    source_id = uuid4()
    start = datetime.now(timezone.utc)

    async def report(
        *, recovered=False, event_id, elapsed, operation=LogImportOperation.PARSE
    ):
        record = (
            diagnostic_events.record_log_import_recovery
            if recovered
            else diagnostic_events.record_log_import_failure
        )
        return await record(
            db_conn,
            source_id=source_id,
            operation=operation,
            event_id=event_id,
            occurred_at=start + timedelta(seconds=elapsed),
        )

    return report


async def test_import_contract_keeps_scope_repeats_recovery_and_redelivery(
    importer, db_conn
):
    first_event = uuid4()
    incident_id = await importer(event_id=first_event, elapsed=0)
    assert incident_id
    assert await importer(event_id=first_event, elapsed=0) is None
    await error_journal.mark_read(db_conn, incident_id)

    assert await importer(event_id=uuid4(), elapsed=2) == incident_id
    assert (
        await importer(
            recovered=True,
            event_id=uuid4(),
            elapsed=3,
            operation=LogImportOperation.READ,
        )
        == 0
    )
    (repeated,) = (
        row for row in await error_journal.recent(db_conn) if row["id"] == incident_id
    )
    assert repeated["repeat_count"] == 2
    assert repeated["last_at"] - repeated["first_at"] == timedelta(seconds=2)
    assert repeated["read_at"] is not None
    assert repeated["recovered_at"] is None
    assert repeated["operation"] == "parse"
    assert "resource" not in repeated.keys()
    assert "Log import failed." in error_journal.read_report(repeated).render()

    recovery_event = uuid4()
    assert await importer(recovered=True, event_id=recovery_event, elapsed=4) == 1
    assert await importer(recovered=True, event_id=recovery_event, elapsed=4) == 0
    assert await importer(event_id=first_event, elapsed=0) is None
    new_id = await importer(event_id=uuid4(), elapsed=5)
    assert new_id and new_id != incident_id
    new, closed = (
        row
        for row in await error_journal.recent(db_conn)
        if row["id"] in {incident_id, new_id}
    )
    assert new["read_at"] is None
    assert new["repeat_count"] == 1
    assert closed["id"] == incident_id
    assert closed["recovered_at"] is not None


async def test_import_adapter_rejects_a_log_path_as_source(db_conn):
    with pytest.raises(TypeError, match="stable UUIDs"):
        await diagnostic_events.record_log_import_failure(
            db_conn,
            source_id="/private/origin/access.log",
            operation=LogImportOperation.READ,
            event_id=uuid4(),
            occurred_at=datetime.now(timezone.utc),
        )


async def test_background_queue_is_bounded_and_propagates_drain_cancellation(
    monkeypatch,
):
    pending = deque(maxlen=2)
    monkeypatch.setattr(diagnostic_events, "_pending", pending)
    resources = [uuid4() for _ in range(3)]
    for resource in resources:
        diagnostic_events.observe(
            Operation.DELETE_TITLE, resource=resource, succeeded=False
        )
    assert [outcome.resource for outcome in pending] == [str(r) for r in resources[1:]]
    previous_pending = tuple(pending)

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield object()

    async def cancelled(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(diagnostic_events, "_write_outcome", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await diagnostic_events.flush_pending(Pool())
    assert tuple(pending) == previous_pending
