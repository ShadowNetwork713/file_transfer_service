"""Shared authentication rate limits."""

import sqlalchemy as sa
from alembic import op

revision = "0002_auth_rate_limits"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "auth_rate_limits",
        sa.Column("scope_key", sa.String(length=80), primary_key=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("auth_rate_limits")
