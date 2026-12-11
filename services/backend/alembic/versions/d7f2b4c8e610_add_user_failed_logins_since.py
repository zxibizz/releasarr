"""add users.failed_logins_since

Revision ID: d7f2b4c8e610
Revises: c5e1a7f3b902
Create Date: 2026-12-11 12:00:00.000000

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'd7f2b4c8e610'
down_revision = 'c5e1a7f3b902'
branch_labels = None
depends_on = None


# Left empty on existing rows: a count with no start has no window left to run,
# so the next failure starts it over.
def upgrade() -> None:
    op.add_column(
        'users', sa.Column('failed_logins_since', sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column('users', 'failed_logins_since')
