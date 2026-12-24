"""Support per-integration rolling acceptance windows."""

from alembic import op

revision = "07ab3e13097e"
down_revision = "89ee713a0042"


def upgrade():
    op.create_index("ix_intake_acceptance", "intake_events", ["integration_id", "accepted_at"])


def downgrade():
    op.drop_index("ix_intake_acceptance", table_name="intake_events")
