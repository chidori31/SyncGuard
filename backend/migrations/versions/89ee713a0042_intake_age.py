"""Preserve original intake time independently of delivery rescheduling."""

import sqlalchemy as sa
from alembic import op

revision = "89ee713a0042"
down_revision = "768ffb403a11"


def upgrade():
    op.add_column("intake_events", sa.Column("accepted_at", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("intake_events", "accepted_at")
