"""add media_requests.root_folder_path

Revision ID: a9d4e6b2c801
Revises: c7e2a9d4b158
Create Date: 2026-12-21 12:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'a9d4e6b2c801'
down_revision = 'c7e2a9d4b158'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('media_requests') as batch_op:
        batch_op.add_column(sa.Column('root_folder_path', sa.String(length=1024), nullable=True))
        batch_op.create_index('ix_media_requests_root_folder_path', ['root_folder_path'])


def downgrade() -> None:
    with op.batch_alter_table('media_requests') as batch_op:
        batch_op.drop_index('ix_media_requests_root_folder_path')
        batch_op.drop_column('root_folder_path')
