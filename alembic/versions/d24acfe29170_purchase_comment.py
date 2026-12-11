"""Store the customer's order comment."""
from alembic import op
import sqlalchemy as sa

revision = 'd24acfe29170'
down_revision = 'f941a7b3d650'
branch_labels = None
depends_on = None


def upgrade():
  op.add_column('purchases', sa.Column('comment', sa.Text(), nullable=True))


def downgrade():
  with op.batch_alter_table('purchases') as batch:
    batch.drop_column('comment')
