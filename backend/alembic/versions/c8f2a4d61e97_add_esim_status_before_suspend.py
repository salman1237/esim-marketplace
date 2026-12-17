"""add esim_profiles.status_before_suspend

eSIM Access statuses seen by telemetry (webhook or refresh) are now
persisted on the profile, including SUSPENDED; this remembers what the
profile was before, so un-suspending restores it. Reuses the existing
esimstatus enum type. Nullable, no backfill.

Revision ID: c8f2a4d61e97
Revises: b5d1e8f40a62
Create Date: 2026-12-08 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = 'c8f2a4d61e97'
down_revision: Union[str, None] = 'b5d1e8f40a62'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('esim_profiles', sa.Column(
        'status_before_suspend', postgresql.ENUM(name='esimstatus', create_type=False), nullable=True,
    ))


def downgrade() -> None:
    op.drop_column('esim_profiles', 'status_before_suspend')
