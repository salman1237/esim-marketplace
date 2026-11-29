"""add PRODUCT_LIST message type and support_message_products

FR-C514: one AI message can carry several package cards (e.g. every
Bangladesh package) instead of one PRODUCT_SHARE message per package. A
link table, not a JSON array, so cards stay live (current price and
availability) rather than a snapshot - see app/models/support.py.

Revision ID: d4e8b1f07a39
Revises: c1a9f3e52b07
Create Date: 2026-11-29 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd4e8b1f07a39'
down_revision: Union[str, None] = 'c1a9f3e52b07'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ALTER TYPE ... ADD VALUE can't run inside a transaction block on
    # older Postgres; autocommit_block keeps it safe on every version.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE messagetype ADD VALUE IF NOT EXISTS 'PRODUCT_LIST'")

    op.create_table(
        'support_message_products',
        sa.Column('message_id', sa.String(length=36), sa.ForeignKey('support_messages.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('product_id', sa.String(length=36), sa.ForeignKey('products.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('position', sa.Integer(), nullable=False, server_default='0'),
    )


def downgrade() -> None:
    op.drop_table('support_message_products')
    # Postgres can't drop a single enum value; any PRODUCT_LIST rows would
    # need converting first, and the unused value is harmless left behind.
    op.execute("UPDATE support_messages SET message_type = 'TEXT' WHERE message_type = 'PRODUCT_LIST'")
