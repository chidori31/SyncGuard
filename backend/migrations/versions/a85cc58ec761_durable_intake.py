"""Durable intake events, delivery state and processing receipts."""

import sqlalchemy as sa
from alembic import op

revision = "a85cc58ec761"
down_revision = "4b9a05587d84"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "intake_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("integration_id", sa.String(36), sa.ForeignKey("integrations.id"), nullable=False),
        sa.Column("event_key", sa.String(128), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.UniqueConstraint("integration_id", "event_key"),
    )
    op.create_table(
        "intake_deliveries",
        sa.Column("event_id", sa.String(36), sa.ForeignKey("intake_events.id"), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "intake_receipts",
        sa.Column("event_id", sa.String(36), sa.ForeignKey("intake_events.id"), primary_key=True),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("intake_receipts")
    op.drop_table("intake_deliveries")
    op.drop_table("intake_events")
