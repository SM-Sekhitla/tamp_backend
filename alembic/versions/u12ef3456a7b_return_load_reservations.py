"""Conditional two-party return-load reservations."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "u12ef3456a7b"
down_revision = "t01de2345f6"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "return_load_reservations",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("truck_id", sa.String(80), sa.ForeignKey("trucks.id"), nullable=False),
        sa.Column("load_id", sa.String(80), sa.ForeignKey("loads.id"), nullable=False),
        sa.Column("parent_trip_id", sa.String(80), sa.ForeignKey("trips.id"), nullable=False),
        sa.Column("supplier_id", sa.String(80), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column(
            "organisation_id", sa.String(80), sa.ForeignKey("organisations.id"), nullable=False
        ),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
    )
    for column in (
        "truck_id",
        "load_id",
        "parent_trip_id",
        "supplier_id",
        "organisation_id",
        "status",
    ):
        op.create_index(
            f"ix_return_load_reservations_{column}", "return_load_reservations", [column]
        )
    op.create_index(
        "one_pending_return_per_truck",
        "return_load_reservations",
        ["truck_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('REQUESTED', 'RESERVED')"),
    )


def downgrade():
    op.drop_table("return_load_reservations")
