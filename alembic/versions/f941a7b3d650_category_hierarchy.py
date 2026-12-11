"""Store the parent folder of each catalog category."""
import sqlalchemy as sa
from alembic import op

revision = 'f941a7b3d650'
down_revision = '4a9f51c8d203'
branch_labels = None
depends_on = None


def upgrade():
  with op.batch_alter_table('categories') as batch:
    batch.add_column(sa.Column('parent_id', sa.Integer(), nullable=True))
    batch.add_column(sa.Column('source_path_key', sa.String(64), nullable=True))
    batch.create_unique_constraint('uq_categories_source_path', ['source_path_key'])
    batch.create_index('ix_categories_parent_id', ['parent_id'])
    batch.create_foreign_key('fk_categories_parent', 'categories', ['parent_id'], ['id'])


def downgrade():
  with op.batch_alter_table('categories') as batch:
    batch.drop_constraint('fk_categories_parent', type_='foreignkey')
    batch.drop_constraint('uq_categories_source_path', type_='unique')
    batch.drop_column('source_path_key')
    batch.drop_index('ix_categories_parent_id')
    batch.drop_column('parent_id')
