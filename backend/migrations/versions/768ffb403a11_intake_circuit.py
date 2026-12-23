"""Persist the intake connector cooldown across worker restarts."""

import sqlalchemy as sa
from alembic import op

revision = "768ffb403a11"
down_revision = "1a9c24c2cf20"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("integrations", sa.Column("intake_retry_after", sa.DateTime(timezone=True)))
    op.add_column("integrations", sa.Column("intake_failures", sa.Integer(), nullable=False, server_default="0"))


def downgrade():
    op.drop_column("integrations", "intake_failures")
    op.drop_column("integrations", "intake_retry_after")
