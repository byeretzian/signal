"""Persist drafting claims and attempt history."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_0006"
down_revision = "20261128_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workflow_runs",
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "workflow_runs", sa.Column("attempts", sa.JSON(), nullable=False, server_default="[]")
    )
    op.add_column("workflow_runs", sa.Column("claim_token", sa.Uuid()))
    op.add_column("workflow_runs", sa.Column("claim_expires_at", sa.DateTime(timezone=True)))
    op.execute("""
        UPDATE workflow_runs
        SET attempt_count = failure_count + CASE WHEN drafted_at IS NULL THEN 0 ELSE 1 END
    """)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            DO $$ BEGIN
                IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'signal_drafter') THEN
                    GRANT UPDATE (attempt_count, attempts, claim_token, claim_expires_at)
                        ON workflow_runs TO signal_drafter;
                END IF;
            END $$;
        """)


def downgrade() -> None:
    for name in ("claim_expires_at", "claim_token", "attempts", "attempt_count"):
        op.drop_column("workflow_runs", name)
