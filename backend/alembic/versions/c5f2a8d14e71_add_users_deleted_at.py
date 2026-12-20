"""add users.deleted_at (FR-U01 self-service account deletion)

Revision ID: c5f2a8d14e71
Revises: b4e1f7a92c30
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'c5f2a8d14e71'
down_revision: Union[str, None] = 'b4e1f7a92c30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('deleted_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column('users', 'deleted_at')
