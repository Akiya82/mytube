"""Write safe reports alongside their owning transitions and read recent errors."""

import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import asyncpg

from orchestrator.error_reports import SafeErrorReport

_RETENTION_DAYS = 90
_PRUNE_BATCH_SIZE = 500
_MAX_RECENT = 200


def _encoded(report: SafeErrorReport) -> str:
    if not isinstance(report, SafeErrorReport):
        raise TypeError("Journal entries require a safe report")
    return json.dumps(report.to_payload(), ensure_ascii=False)


def read_report(row: asyncpg.Record) -> SafeErrorReport:
    return SafeErrorReport.from_payload(json.loads(row["report"]))


async def record_terminal(
    conn: asyncpg.Connection,
    *,
    event_id: str | UUID,
    report: SafeErrorReport,
    edition_id: UUID | None = None,
    playlist_id: UUID | None = None,
) -> UUID | None:
    """Insert one immutable accepted failure. The caller owns its transaction."""
    return await conn.fetchval(
        """
        INSERT INTO error_incidents
            (terminal_event_id, edition_id, playlist_id, attempt, reason_key, report, first_at, last_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $7)
        ON CONFLICT (terminal_event_id) DO NOTHING
        RETURNING id
        """,
        str(event_id),
        edition_id,
        playlist_id,
        report.attempt,
        report.reason_key,
        _encoded(report),
        report.occurred_at,
    )


async def _lock_scope(conn: asyncpg.Connection, scope: tuple[str, str, str]) -> None:
    # One lock orders recovery and failure for this resource. The hash is
    # only a lock identifier; journal identity uses the full typed scope.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", json.dumps(scope)
    )


async def _claim_event(
    conn: asyncpg.Connection, scope: tuple[str, str, str], event_id: str | UUID | None
) -> bool:
    if event_id is None:
        return True
    return bool(
        await conn.fetchval(
            """
        INSERT INTO error_producer_events (producer, operation, resource, event_id)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT DO NOTHING
        RETURNING true
        """,
            *scope,
            str(event_id),
        )
    )


async def record_failure(
    conn: asyncpg.Connection,
    *,
    producer: str,
    operation: str,
    resource: str,
    report: SafeErrorReport,
    event_id: str | UUID | None = None,
) -> UUID | None:
    """Open or repeat an incident. Stable producer event IDs are idempotent."""
    scope = (producer, operation, resource)
    async with conn.transaction():
        await _lock_scope(conn, scope)
        if not await _claim_event(conn, scope, event_id):
            return None
        return await conn.fetchval(
            """
            INSERT INTO error_incidents
                (producer, operation, resource, reason_key, report, first_at, last_at)
            SELECT $1, $2, $3, $4, $5, $6, $6
            WHERE NOT EXISTS (
                SELECT 1 FROM error_incidents
                WHERE producer = $1 AND operation = $2 AND resource = $3
                    AND recovered_at > $6
            )
            ON CONFLICT (producer, operation, resource, reason_key)
                WHERE terminal_event_id IS NULL AND recovered_at IS NULL
            DO UPDATE SET
                first_at = LEAST(error_incidents.first_at, EXCLUDED.first_at),
                last_at = GREATEST(error_incidents.last_at, EXCLUDED.last_at),
                repeat_count = error_incidents.repeat_count + 1,
                report = CASE
                    WHEN EXCLUDED.last_at >= error_incidents.last_at THEN EXCLUDED.report
                    ELSE error_incidents.report
                END
            RETURNING id
            """,
            *scope,
            report.reason_key,
            _encoded(report),
            report.occurred_at,
        )


async def record_recovery(
    conn: asyncpg.Connection,
    *,
    producer: str,
    operation: str,
    resource: str,
    occurred_at: datetime,
    event_id: str | UUID | None = None,
) -> int:
    """Close incidents for one definitively recovered operation and resource."""
    scope = (producer, operation, resource)
    async with conn.transaction():
        await _lock_scope(conn, scope)
        if not await _claim_event(conn, scope, event_id):
            return 0
        return await conn.fetchval(
            """
            WITH recovered AS (
                UPDATE error_incidents SET recovered_at = $4
                WHERE producer = $1 AND operation = $2 AND resource = $3
                    AND terminal_event_id IS NULL AND recovered_at IS NULL AND last_at <= $4
                RETURNING id
            )
            SELECT count(*) FROM recovered
            """,
            *scope,
            occurred_at,
        )


async def recent(conn: asyncpg.Connection, *, limit: int = 100) -> list[asyncpg.Record]:
    # Resource identity stays in the internal columns and is not included
    # in the recent records consumed by the UI.
    return await conn.fetch(
        """
        SELECT id, producer, operation, reason_key, first_at, last_at,
            repeat_count, read_at, recovered_at, edition_id, playlist_id, attempt, report
        FROM error_incidents
        ORDER BY (read_at IS NOT NULL), last_at DESC, id DESC
        LIMIT $1
        """,
        min(max(1, limit), _MAX_RECENT),
    )


async def unread_count(conn: asyncpg.Connection) -> int:
    return await conn.fetchval(
        "SELECT count(*) FROM error_incidents WHERE read_at IS NULL"
    )


async def mark_read(conn: asyncpg.Connection, incident_id: UUID) -> bool:
    """Update only the named row and keep the first read time on retries."""
    return bool(
        await conn.fetchval(
            """
        UPDATE error_incidents SET read_at = COALESCE(read_at, CURRENT_TIMESTAMP)
        WHERE id = $1
        RETURNING true
        """,
            incident_id,
        )
    )


async def current_reports(
    conn: asyncpg.Connection,
    *,
    edition_ids: tuple[UUID, ...] = (),
    playlist_ids: tuple[UUID, ...] = (),
) -> tuple[dict[UUID, SafeErrorReport], dict[UUID, SafeErrorReport]]:
    """Load the latest stored report for requested Library rows in two batches.

    Legacy failures without a journal row are absent from the returned maps.
    Their renderer can use the existing localized reason at that row.
    """
    editions = await _reports_for(conn, "edition_id", edition_ids)
    playlists = await _reports_for(conn, "playlist_id", playlist_ids)
    return editions, playlists


async def _reports_for(
    conn: asyncpg.Connection, column: str, identifiers: tuple[UUID, ...]
) -> dict[UUID, SafeErrorReport]:
    if not identifiers:
        return {}
    rows = await conn.fetch(
        f"""
        SELECT DISTINCT ON ({column}) {column}, report
        FROM error_incidents
        WHERE {column} = ANY($1::uuid[])
        ORDER BY {column}, last_at DESC, id DESC
        """,
        identifiers,
    )
    return {row[column]: read_report(row) for row in rows}


@dataclass(frozen=True)
class LibraryFailure:
    incident_id: UUID | None
    job_id: UUID | None
    attempt: int | None
    finished_at: datetime | None
    report: SafeErrorReport | None


async def current_library_failures(
    conn: asyncpg.Connection,
    *,
    edition_ids: tuple[UUID, ...],
    playlist_ids: tuple[UUID, ...],
) -> dict[tuple[str, UUID], LibraryFailure]:
    """Resolve both row types in one batch, guarding against obsolete attempts."""
    if not edition_ids and not playlist_ids:
        return {}
    rows = await conn.fetch(
        """
        WITH requested(kind, resource_id) AS (
            SELECT 'edition', unnest($1::uuid[])
            UNION ALL
            SELECT 'playlist', unnest($2::uuid[])
        ),
        matching_jobs AS (
            SELECT 'edition' AS kind, edition_id AS resource_id, id, attempts, finished_at, created_at
            FROM jobs WHERE edition_id = ANY($1)
            UNION ALL
            SELECT 'playlist', playlist_id, id, attempts, finished_at, created_at
            FROM jobs WHERE playlist_id = ANY($2)
        ),
        latest_jobs AS (
            SELECT DISTINCT ON (kind, resource_id)
                kind, resource_id, id, attempts, finished_at
            FROM matching_jobs ORDER BY kind, resource_id, created_at DESC, id DESC
        )
        SELECT request.kind, request.resource_id, job.id AS job_id, job.attempts,
            job.finished_at, incident.id AS incident_id, incident.report
        FROM requested request
        LEFT JOIN latest_jobs job USING (kind, resource_id)
        LEFT JOIN LATERAL (
            SELECT id, report
            FROM error_incidents
            WHERE ((request.kind = 'edition' AND edition_id = request.resource_id)
                OR (request.kind = 'playlist' AND playlist_id = request.resource_id))
                AND (job.id IS NULL OR terminal_event_id = 'job:' || job.id || ':' || job.attempts)
            ORDER BY last_at DESC, id DESC LIMIT 1
        ) incident ON true
        """,
        edition_ids,
        playlist_ids,
    )
    return {
        (row["kind"], row["resource_id"]): LibraryFailure(
            row["incident_id"],
            row["job_id"],
            row["attempts"],
            row["finished_at"],
            read_report(row) if row["report"] is not None else None,
        )
        for row in rows
    }


async def prune(conn: asyncpg.Connection) -> int:
    """Remove at most 500 old closed reports and 500 old producer IDs per pass.

    Keep open recurring incidents and reports from the last 90 days whether
    or not the operator has read them. Stable producer event replay is
    deduplicated for at least 90 days after the event was recorded.
    """
    async with conn.transaction():
        deleted = await conn.fetchval(
            """
            WITH expired AS (
                SELECT id FROM error_incidents
                WHERE (terminal_event_id IS NOT NULL OR recovered_at IS NOT NULL)
                    AND COALESCE(recovered_at, last_at) < CURRENT_TIMESTAMP - make_interval(days => $1)
                ORDER BY COALESCE(recovered_at, last_at), id
                FOR UPDATE SKIP LOCKED LIMIT $2
            ), deleted AS (
                DELETE FROM error_incidents WHERE id IN (SELECT id FROM expired) RETURNING id
            )
            SELECT count(*) FROM deleted
            """,
            _RETENTION_DAYS,
            _PRUNE_BATCH_SIZE,
        )
        await conn.execute(
            """
            WITH expired AS (
                SELECT producer, operation, resource, event_id FROM error_producer_events
                WHERE recorded_at < CURRENT_TIMESTAMP - make_interval(days => $1)
                ORDER BY recorded_at
                FOR UPDATE SKIP LOCKED LIMIT $2
            )
            DELETE FROM error_producer_events AS event USING expired
            WHERE (event.producer, event.operation, event.resource, event.event_id)
                = (expired.producer, expired.operation, expired.resource, expired.event_id)
            """,
            _RETENTION_DAYS,
            _PRUNE_BATCH_SIZE,
        )
    return deleted
