"""Verified customer access to Market history."""
from alembic import op
import sqlalchemy as sa

revision = "a78ef9012b34"
down_revision = "z67de8901f2a"


def upgrade():
    op.create_table(
        "market_customers",
        sa.Column("email", sa.String(254), primary_key=True),
        sa.Column("password_hash", sa.String(512)),
        sa.Column("session_hash", sa.String(64), unique=True),
        sa.Column("expires", sa.DateTime(timezone=True)),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("failures", sa.Integer, nullable=False),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_market_customer_requests", "market_requests", [sa.text("lower(email)")])


def downgrade():
    op.drop_index("ix_market_customer_requests", table_name="market_requests")
    op.drop_table("market_customers")
