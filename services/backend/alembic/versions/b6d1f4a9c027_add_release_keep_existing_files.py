"""add releases.keep_existing_files, release_files.skip_reason

Revision ID: b6d1f4a9c027
Revises: a4c8e2f6b013
Create Date: 2026-12-12 12:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'b6d1f4a9c027'
down_revision = 'a4c8e2f6b013'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'releases',
        sa.Column('keep_existing_files', sa.Boolean(), server_default='0', nullable=False),
    )
    op.add_column('release_files', sa.Column('skip_reason', sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column('release_files', 'skip_reason')
    op.drop_column('releases', 'keep_existing_files')
