from alembic import op
import sqlalchemy as sa

revision = '91dc13a742fe'
down_revision = 'a6c32be91f07'


def upgrade():
  op.add_column('purchase_submissions', sa.Column('warehouse_state', sa.String(255), nullable=True))


def downgrade():
  op.drop_column('purchase_submissions', 'warehouse_state')
