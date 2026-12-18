"""create request_file_hints

Revision ID: c7e2a9d4b158
Revises: b6d1f4a9c027
Create Date: 2026-12-18 12:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'c7e2a9d4b158'
down_revision = 'b6d1f4a9c027'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'request_file_hints',
        sa.Column('request_id', sa.String(length=64), nullable=False),
        sa.Column('file_key', sa.String(length=512), nullable=False),
        sa.Column('excluded', sa.Boolean(), server_default='0', nullable=False),
        sa.Column('season', sa.Integer(), nullable=True),
        sa.Column('episode', sa.Integer(), nullable=True),
        sa.Column(
            'updated_at',
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            'excluded OR (season IS NOT NULL AND episode IS NOT NULL)',
            name='ck_request_file_hints_target',
        ),
        sa.ForeignKeyConstraint(['request_id'], ['media_requests.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('request_id', 'file_key'),
    )


def downgrade() -> None:
    op.drop_table('request_file_hints')
