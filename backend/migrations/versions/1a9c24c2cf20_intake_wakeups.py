"""Store optional RabbitMQ wake-ups alongside accepted intake events."""

import sqlalchemy as sa
from alembic import op

revision = "1a9c24c2cf20"
down_revision = "ed105b795bb4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "intake_wakeups",
        sa.Column("event_id", sa.String(36), sa.ForeignKey("intake_events.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("published_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_intake_wakeups_unsent",
        "intake_wakeups",
        ["event_id"],
        postgresql_where=sa.text("published_at IS NULL"),
    )


def downgrade():
    op.drop_table("intake_wakeups")
