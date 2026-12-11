"""Backfill natural sort keys for option codes."""
from alembic import op
import sqlalchemy as sa

from src.core.color_sort import color_sort_key

revision = 'a6c32be91f07'
down_revision = 'd24acfe29170'
branch_labels = None
depends_on = None


def upgrade():
  op.add_column('attribute_options', sa.Column('value_sort_key', sa.LargeBinary(), nullable=True))
  conn = op.get_bind()
  options = sa.table('attribute_options', sa.column('id'), sa.column('value'), sa.column('value_sort_key', sa.LargeBinary()))
  rows = conn.execute(sa.select(options.c.id, options.c.value)).all()
  if rows:
    conn.execute(options.update().where(options.c.id == sa.bindparam('option_id')).values(value_sort_key=sa.bindparam('key')),
      [dict(option_id=row.id, key=color_sort_key(row.value)) for row in rows])
  with op.batch_alter_table('attribute_options') as batch:
    batch.alter_column('value_sort_key', existing_type=sa.LargeBinary(), nullable=False)


def downgrade():
  with op.batch_alter_table('attribute_options') as batch:
    batch.drop_column('value_sort_key')
