"""add esim_telemetry.smdp_status

eSIM Access reports whether the profile is on the phone (smdpStatus)
separately from the data plan (esimStatus). Storing it lets the status
page show "Onboard" (installed, no data used yet) instead of "Not
installed yet". Nullable, no backfill: the next status refresh fills it.

Revision ID: b5d1e8f40a62
Revises: a3e9d5c71f28
Create Date: 2026-12-08 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b5d1e8f40a62'
down_revision: Union[str, None] = 'a3e9d5c71f28'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('esim_telemetry', sa.Column('smdp_status', sa.String(length=30), nullable=True))


def downgrade() -> None:
    op.drop_column('esim_telemetry', 'smdp_status')
