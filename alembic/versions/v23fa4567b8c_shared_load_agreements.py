"""Shared-load planning agreements and independent customer consent."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision='v23fa4567b8c'
down_revision='u12ef3456a7b'
branch_labels=None
depends_on=None

def upgrade():
    columns=[sa.Column('id',sa.String(80),primary_key=True)]
    for key,target in [('truck_id','trucks'),('first_load_id','loads'),('second_load_id','loads'),('supplier_id','organisations'),('first_owner_id','organisations'),('second_owner_id','organisations')]:
        columns.append(sa.Column(key,sa.String(80),sa.ForeignKey(target+'.id'),nullable=False))
    op.create_table('shared_load_agreements',*columns,sa.Column('status',sa.String(30),nullable=False),sa.Column('created_at',sa.DateTime(timezone=True),nullable=False),sa.Column('data',sa.JSON().with_variant(JSONB(),'postgresql'),nullable=False))
    for key in ['truck_id','first_load_id','second_load_id','supplier_id','first_owner_id','second_owner_id','status']:
        op.create_index('ix_shared_load_agreements_'+key,'shared_load_agreements',[key])

def downgrade():
    op.drop_table('shared_load_agreements')
