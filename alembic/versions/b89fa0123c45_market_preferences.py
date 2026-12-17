"""Save Market customer preferences."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from alembic import op

revision = "b89fa0123c45"
down_revision = "a78ef9012b34"


def upgrade():
    op.add_column("market_customers", sa.Column("preferences", JSONB, nullable=False, server_default="{}"))


def downgrade():
    op.drop_column("market_customers", "preferences")
