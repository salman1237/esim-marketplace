"""add push_devices and push_notifications

FR-N01..N03: FCM push notifications to the mobile app (device tokens, the
in-app inbox / delivery log, once-only package alerts via dedupe_key).

Revision ID: b4e1f7a92c30
Revises: a7d3e9c15b20
Create Date: 2026-12-19 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b4e1f7a92c30'
down_revision: Union[str, None] = 'a7d3e9c15b20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'push_devices',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('user_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('token', sa.String(length=512), nullable=False),
        sa.Column('platform', sa.String(length=10), nullable=False, server_default='android'),
        sa.Column('app_version', sa.String(length=40), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_push_devices_user_id', 'push_devices', ['user_id'])
    op.create_index('ix_push_devices_token', 'push_devices', ['token'], unique=True)

    op.create_table(
        'push_notifications',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('user_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=True),
        sa.Column('kind', sa.String(length=20), nullable=False, server_default='ADMIN'),
        sa.Column('title', sa.String(length=120), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('data', sa.JSON(), nullable=True),
        sa.Column('esim_profile_id', sa.String(length=36),
                  sa.ForeignKey('esim_profiles.id', ondelete='SET NULL'), nullable=True),
        sa.Column('dedupe_key', sa.String(length=120), nullable=True),
        sa.Column('sent_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('failed_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('created_by', sa.String(length=36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_push_notifications_user_id', 'push_notifications', ['user_id'])
    op.create_index('ix_push_notifications_kind', 'push_notifications', ['kind'])
    op.create_index('ix_push_notifications_created_at', 'push_notifications', ['created_at'])
    op.create_index('ix_push_notifications_dedupe_key', 'push_notifications', ['dedupe_key'], unique=True)


def downgrade() -> None:
    op.drop_index('ix_push_notifications_dedupe_key', table_name='push_notifications')
    op.drop_index('ix_push_notifications_created_at', table_name='push_notifications')
    op.drop_index('ix_push_notifications_kind', table_name='push_notifications')
    op.drop_index('ix_push_notifications_user_id', table_name='push_notifications')
    op.drop_table('push_notifications')
    op.drop_index('ix_push_devices_token', table_name='push_devices')
    op.drop_index('ix_push_devices_user_id', table_name='push_devices')
    op.drop_table('push_devices')
