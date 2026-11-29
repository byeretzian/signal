"""Persist drafting failures and retry eligibility."""

import sqlalchemy as sa
from alembic import op

revision = "20261128_0005"
down_revision = "20261127_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workflow_runs",
        sa.Column("failure_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("workflow_runs", sa.Column("last_error", sa.String(128)))
    for name in ("last_failed_at", "next_retry_at"):
        op.add_column("workflow_runs", sa.Column(name, sa.DateTime(timezone=True)))
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            DO $$ BEGIN
                IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'signal_drafter') THEN
                    GRANT UPDATE (failure_count, last_error, last_failed_at, next_retry_at)
                        ON workflow_runs TO signal_drafter;
                END IF;
                IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'signal_api') THEN
                    GRANT SELECT (workflow, snapshot_date, drafted_at, failure_count,
                        last_error, last_failed_at, next_retry_at) ON workflow_runs TO signal_api;
                END IF;
            END $$;
        """)


def downgrade() -> None:
    for name in ("next_retry_at", "last_failed_at", "last_error", "failure_count"):
        op.drop_column("workflow_runs", name)
