"""Add artist watchlist tracking."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261021_0002"
down_revision: str | None = "20260816_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "artist_tracking",
        sa.Column(
            "artist_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("artists.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("status", sa.String(30), nullable=False, server_default="watched"),
        sa.Column("refresh_interval_hours", sa.Integer(), nullable=False, server_default="24"),
        sa.Column("last_refreshed_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.execute(
        """
        INSERT INTO artist_tracking (artist_id, status, refresh_interval_hours, created_at)
        SELECT DISTINCT a.id, 'watched', 24, CURRENT_TIMESTAMP
        FROM artists AS a
        JOIN artist_external_ids AS e ON e.artist_id = a.id
        WHERE e.provider = 'musicbrainz'
        """
    )


def downgrade() -> None:
    op.drop_table("artist_tracking")
