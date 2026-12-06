"""Independent shared-shipment billing; no synthetic legacy trip records."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = 'x45bc6789d0e'
down_revision = 'w34ab5678c9d'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('shared_invoices',
        sa.Column('id', sa.String(80), primary_key=True),
        sa.Column('journey_id', sa.String(80), sa.ForeignKey('shared_journeys.id'), nullable=False),
        sa.Column('load_id', sa.String(80), sa.ForeignKey('loads.id'), nullable=False),
        sa.Column('customer_id', sa.String(80), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('supplier_id', sa.String(80), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('status', sa.String(30), nullable=False),
        sa.Column('data', sa.JSON().with_variant(JSONB(), 'postgresql'), nullable=False),
        sa.UniqueConstraint('journey_id', 'load_id', name='one_shared_invoice_per_shipment'))
    for key in ('journey_id', 'load_id', 'customer_id', 'supplier_id', 'status'):
        op.create_index('ix_shared_invoices_' + key, 'shared_invoices', [key])


def downgrade():
    op.drop_table('shared_invoices')
