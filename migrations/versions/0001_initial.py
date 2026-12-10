"""Initial business schema."""

from alembic import op

from app.api.database import Base
from app.api import models

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

INITIAL_TABLES = [
    models.User.__table__,
    models.Document.__table__,
    models.BlockchainTransaction.__table__,
    models.DocumentPermission.__table__,
    models.RegistrationOutbox.__table__,
    models.AuditLog.__table__,
    models.Notification.__table__,
]


def upgrade():
    Base.metadata.create_all(bind=op.get_bind(), tables=INITIAL_TABLES)


def downgrade():
    Base.metadata.drop_all(bind=op.get_bind(), tables=INITIAL_TABLES)
