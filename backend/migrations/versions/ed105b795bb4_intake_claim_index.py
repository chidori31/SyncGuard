"""Index pending intake deliveries in claim order."""

import sqlalchemy as sa
from alembic import op

revision = "ed105b795bb4"
down_revision = "a85cc58ec761"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "ix_intake_deliveries_pending",
        "intake_deliveries",
        ["available_at", "event_id"],
        postgresql_where=sa.text("state = 'pending'"),
    )


def downgrade():
    op.drop_index("ix_intake_deliveries_pending", table_name="intake_deliveries")
