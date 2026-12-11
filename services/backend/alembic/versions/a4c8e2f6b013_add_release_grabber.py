"""add releases.grabbed_by_user_id, releases.torrent_added, release_files.mapped_freely

Revision ID: a4c8e2f6b013
Revises: d7f2b4c8e610
Create Date: 2026-12-11 14:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'a4c8e2f6b013'
down_revision = 'd7f2b4c8e610'
branch_labels = None
depends_on = None


# Nothing recorded who grabbed the existing releases, or whether their torrent was
# in the client before, so both stay empty there; see the models for how that reads.
def upgrade() -> None:
    op.add_column('releases', sa.Column('grabbed_by_user_id', sa.String(length=64), nullable=True))
    op.add_column('releases', sa.Column('torrent_added', sa.Boolean(), nullable=True))
    op.add_column(
        'release_files',
        sa.Column('mapped_freely', sa.Boolean(), server_default='0', nullable=False),
    )


def downgrade() -> None:
    op.drop_column('release_files', 'mapped_freely')
    op.drop_column('releases', 'torrent_added')
    op.drop_column('releases', 'grabbed_by_user_id')
