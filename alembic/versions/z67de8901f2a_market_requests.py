"""Private Market price negotiations."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "z67de8901f2a"
down_revision = "y56cd7890e1f"


def upgrade():
    op.create_table(
        "market_requests",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("expires", sa.DateTime(timezone=True), nullable=False, index=True),
        sa.Column("data", JSONB, nullable=False),
        sa.Column("photos", JSONB, nullable=False),
    )
    op.create_index(
        "ix_market_participants",
        "market_requests",
        [sa.text("(data -> 'offers')")],
        postgresql_using="gin",
    )


def downgrade():
    op.drop_table("market_requests")
