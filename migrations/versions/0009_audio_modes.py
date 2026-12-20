"""Store requested audio modes without changing legacy jobs and editions."""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("jobs", "editions"):
        op.execute(
            f"ALTER TABLE {table} ADD COLUMN audio_mode text "
            f"CONSTRAINT {table}_audio_mode_check "
            "CHECK (audio_mode IN ('aac', 'ac3', 'stereo', 'copy'))"
        )


def downgrade() -> None:
    for table in ("editions", "jobs"):
        op.execute(f"ALTER TABLE {table} DROP COLUMN audio_mode")
