"""Independent shared freight journey and per-shipment delivery proofs."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision='w34ab5678c9d'
down_revision='v23fa4567b8c'
branch_labels=None
depends_on=None

def upgrade():
    op.create_table('shared_journeys',sa.Column('id',sa.String(80),primary_key=True),
        sa.Column('agreement_id',sa.String(80),sa.ForeignKey('shared_load_agreements.id'),unique=True,nullable=False),
        sa.Column('supplier_id',sa.String(80),sa.ForeignKey('organisations.id'),nullable=False),
        sa.Column('driver_id',sa.String(80),sa.ForeignKey('users.id'),nullable=True),
        sa.Column('status',sa.String(30),nullable=False),
        sa.Column('data',sa.JSON().with_variant(JSONB(),'postgresql'),nullable=False))
    for key in ['supplier_id','driver_id','status']: op.create_index('ix_shared_journeys_'+key,'shared_journeys',[key])

def downgrade(): op.drop_table('shared_journeys')
