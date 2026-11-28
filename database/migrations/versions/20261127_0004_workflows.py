"""Add durable workflow drafts, approvals, and publications."""

import sqlalchemy as sa
from alembic import op

revision = "20261127_0004"
down_revision = "20261127_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workflow_runs",
        sa.Column("workflow", sa.String(50), primary_key=True),
        sa.Column(
            "snapshot_date",
            sa.Date(),
            sa.ForeignKey("collection_runs.snapshot_date"),
            primary_key=True,
        ),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trigger_input", sa.JSON(), nullable=False),
        sa.Column("drafted_at", sa.DateTime(timezone=True)),
        sa.Column("draft", sa.JSON()),
    )
    op.create_table(
        "digest_approvals",
        sa.Column("workflow", sa.String(50), primary_key=True),
        sa.Column("snapshot_date", sa.Date(), primary_key=True),
        sa.Column("draft_hash", sa.String(64), nullable=False),
        sa.Column("approved_by", sa.String(255), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workflow", "snapshot_date"], ["workflow_runs.workflow", "workflow_runs.snapshot_date"]
        ),
        sa.CheckConstraint("workflow = 'artist-growth'", name="ck_approval_growth_workflow"),
        sa.UniqueConstraint("workflow", "snapshot_date", "draft_hash", name="uq_approval_version"),
    )
    op.create_table(
        "digest_publications",
        sa.Column("workflow", sa.String(50), primary_key=True),
        sa.Column("snapshot_date", sa.Date(), primary_key=True),
        sa.Column("draft_hash", sa.String(64), nullable=False),
        sa.Column("draft", sa.JSON(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_by", sa.String(255), nullable=False),
        sa.Column("undone_at", sa.DateTime(timezone=True)),
        sa.Column("undone_by", sa.String(255)),
        sa.ForeignKeyConstraint(
            ["workflow", "snapshot_date", "draft_hash"],
            [
                "digest_approvals.workflow",
                "digest_approvals.snapshot_date",
                "digest_approvals.draft_hash",
            ],
        ),
    )


def downgrade() -> None:
    op.drop_table("digest_publications")
    op.drop_table("digest_approvals")
    op.drop_table("workflow_runs")
