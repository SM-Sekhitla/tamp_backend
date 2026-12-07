"""Private freight contract workspace foundation."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "y56cd7890e1f"
down_revision = "x45bc6789d0e"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "freight_contracts",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column(
            "organisation_id", sa.String(80), sa.ForeignKey("organisations.id"), nullable=False
        ),
        sa.Column("created_by", sa.String(80), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("request_id", sa.String(36), nullable=False),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.UniqueConstraint("organisation_id", "request_id", name="one_contract_request_per_org"),
    )
    op.create_index(
        "ix_freight_contracts_organisation_id", "freight_contracts", ["organisation_id"]
    )
    op.create_index("ix_freight_contracts_status", "freight_contracts", ["status"])


def downgrade():
    op.drop_table("freight_contracts")
