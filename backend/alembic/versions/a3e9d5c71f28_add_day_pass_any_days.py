"""add Day Pass daily terms on products and bought days/GB on orders

FR-M02: a Day Pass bought for any number of days (1-365). Products get
the package's real daily price/volume from eSIM Access (filled by the next
catalog sync - it runs at every startup); orders get the days and total GB
actually bought. All nullable, no backfill: NULL means "as listed",
exactly today's behaviour.

Revision ID: a3e9d5c71f28
Revises: f2c6d8a1b374
Create Date: 2026-12-08 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a3e9d5c71f28'
down_revision: Union[str, None] = 'f2c6d8a1b374'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('products', sa.Column('supplier_daily_price_scaled', sa.Integer(), nullable=True))
    op.add_column('products', sa.Column('supplier_daily_volume_bytes', sa.BigInteger(), nullable=True))
    op.add_column('orders', sa.Column('day_pass_days', sa.Integer(), nullable=True))
    op.add_column('orders', sa.Column('day_pass_total_gb', sa.Numeric(10, 2), nullable=True))


def downgrade() -> None:
    op.drop_column('orders', 'day_pass_total_gb')
    op.drop_column('orders', 'day_pass_days')
    op.drop_column('products', 'supplier_daily_volume_bytes')
    op.drop_column('products', 'supplier_daily_price_scaled')
