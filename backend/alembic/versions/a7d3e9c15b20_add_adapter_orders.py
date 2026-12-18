"""add adapter_orders

FR-A01: orders for the Triptel eSIM adapter, from the app or the website.
A request record (no price, no payment): staff confirm with the customer.

Revision ID: a7d3e9c15b20
Revises: c8f2a4d61e97
Create Date: 2026-12-18 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7d3e9c15b20'
down_revision: Union[str, None] = 'c8f2a4d61e97'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'adapter_orders',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('order_no', sa.String(length=20), nullable=False),
        sa.Column('user_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('full_name', sa.String(length=120), nullable=False),
        sa.Column('phone', sa.String(length=40), nullable=False),
        sa.Column('email', sa.String(length=255), nullable=True),
        sa.Column('address', sa.Text(), nullable=False),
        sa.Column('quantity', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('source', sa.String(length=10), nullable=False, server_default='WEB'),
        sa.Column('status', sa.String(length=20), nullable=False, server_default='NEW'),
        sa.Column('staff_note', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_adapter_orders_order_no', 'adapter_orders', ['order_no'], unique=True)
    op.create_index('ix_adapter_orders_user_id', 'adapter_orders', ['user_id'])
    op.create_index('ix_adapter_orders_status', 'adapter_orders', ['status'])
    op.create_index('ix_adapter_orders_created_at', 'adapter_orders', ['created_at'])


def downgrade() -> None:
    op.drop_index('ix_adapter_orders_created_at', table_name='adapter_orders')
    op.drop_index('ix_adapter_orders_status', table_name='adapter_orders')
    op.drop_index('ix_adapter_orders_user_id', table_name='adapter_orders')
    op.drop_index('ix_adapter_orders_order_no', table_name='adapter_orders')
    op.drop_table('adapter_orders')
