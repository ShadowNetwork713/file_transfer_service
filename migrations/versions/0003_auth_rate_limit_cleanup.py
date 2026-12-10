"""Index authentication rate limit cleanup."""

from alembic import op

revision = "0003_auth_rate_limit_cleanup"
down_revision = "0002_auth_rate_limits"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "ix_auth_rate_limits_window_started_at",
        "auth_rate_limits",
        ["window_started_at"],
    )


def downgrade():
    op.drop_index("ix_auth_rate_limits_window_started_at", table_name="auth_rate_limits")
