"""Persist safe terminal reports and recurring background incidents."""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE error_incidents (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            terminal_event_id text UNIQUE,
            edition_id uuid,
            playlist_id uuid,
            attempt integer,
            producer text,
            operation text,
            resource text,
            reason_key text NOT NULL,
            report jsonb NOT NULL,
            first_at timestamptz NOT NULL,
            last_at timestamptz NOT NULL,
            repeat_count bigint NOT NULL DEFAULT 1,
            recovered_at timestamptz,
            read_at timestamptz,
            CONSTRAINT error_incidents_event_shape CHECK (
                (terminal_event_id IS NOT NULL AND producer IS NULL AND operation IS NULL
                    AND resource IS NULL AND recovered_at IS NULL AND repeat_count = 1)
                OR
                (terminal_event_id IS NULL AND producer IS NOT NULL AND operation IS NOT NULL
                    AND resource IS NOT NULL AND edition_id IS NULL AND playlist_id IS NULL
                    AND attempt IS NULL)
            ),
            CONSTRAINT error_incidents_timestamps CHECK (
                first_at <= last_at AND (recovered_at IS NULL OR recovered_at >= last_at)
            ),
            CONSTRAINT error_incidents_report_size CHECK (octet_length(report::text) <= 65536),
            CONSTRAINT error_incidents_repeat_count CHECK (repeat_count > 0),
            CONSTRAINT error_incidents_attempt CHECK (attempt >= 0),
            CONSTRAINT error_incidents_one_target CHECK (num_nonnulls(edition_id, playlist_id) <= 1)
        )
    """)
    # Resource identifiers are copied values. Dismissal, job cleanup and
    # catalog deletion have no cascading effect on public reports.
    op.execute("""
        CREATE UNIQUE INDEX error_incidents_active_scope
        ON error_incidents (producer, operation, resource, reason_key)
        WHERE terminal_event_id IS NULL AND recovered_at IS NULL
    """)
    op.execute("""
        CREATE INDEX error_incidents_scope_recovery
        ON error_incidents (producer, operation, resource, recovered_at DESC)
        WHERE recovered_at IS NOT NULL
    """)
    for column in ("edition_id", "playlist_id"):
        op.execute(f"""
            CREATE INDEX error_incidents_latest_{column}
            ON error_incidents ({column}, last_at DESC, id DESC)
            WHERE {column} IS NOT NULL
        """)
    op.execute("""
        CREATE INDEX error_incidents_recent
        ON error_incidents ((read_at IS NOT NULL), last_at DESC, id DESC)
    """)
    op.execute("""
        CREATE INDEX error_incidents_unread
        ON error_incidents (id) WHERE read_at IS NULL
    """)
    op.execute("""
        CREATE INDEX error_incidents_retired
        ON error_incidents ((COALESCE(recovered_at, last_at)), id)
        WHERE terminal_event_id IS NOT NULL OR recovered_at IS NOT NULL
    """)
    op.execute("""
        CREATE TABLE error_producer_events (
            producer text NOT NULL,
            operation text NOT NULL,
            resource text NOT NULL,
            event_id text NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (producer, operation, resource, event_id)
        )
    """)
    op.execute("""
        CREATE INDEX error_producer_events_recorded ON error_producer_events (recorded_at)
    """)


def downgrade() -> None:
    op.execute("DROP TABLE error_producer_events")
    op.execute("DROP TABLE error_incidents")
