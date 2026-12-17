"""add countries.image_url

FR-M01: an admin-set destination photo URL. Nullable, no backfill - no
source of destination photos exists, and null is the honest "no photo".

Revision ID: f2c6d8a1b374
Revises: e7b3a92c4d15
Create Date: 2026-12-08 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f2c6d8a1b374'
down_revision: Union[str, None] = 'e7b3a92c4d15'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('countries', sa.Column('image_url', sa.String(length=500), nullable=True))


def downgrade() -> None:
    op.drop_column('countries', 'image_url')
