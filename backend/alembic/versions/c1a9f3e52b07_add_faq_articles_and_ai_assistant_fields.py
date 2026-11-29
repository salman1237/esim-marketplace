"""add faq_articles, support_tickets.ai_enabled, support_messages.sender_type

AI assistant on support chat, simplified design (FR-C501/C507/C509 - see
D:\\eSim\\docs\\Functional_Requirements.md SS I and DECISIONS.md,
2026-11-29: plain keyword SQL, no vector DB). Adds:
- faq_articles: staff-authored content the AI's keyword lookup
  (kb_svc.find_faq) searches.
- support_tickets.ai_enabled: true by default for every existing and new
  ticket - an already-answered ticket isn't retroactively handed to the
  AI by this migration; it only matters going forward (post_message's
  own logic decides when to flip it).
- support_messages.sender_type: additive alongside the existing is_staff
  bool, defaulted CUSTOMER for every existing row (correct for every
  message that predates this feature - none of them were ever AI- or
  is_staff-inconsistent).

Revision ID: c1a9f3e52b07
Revises: a8d2c40f916e
Create Date: 2026-11-29 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c1a9f3e52b07'
down_revision: Union[str, None] = 'a8d2c40f916e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

sender_type_enum = sa.Enum('CUSTOMER', 'STAFF', 'AI', name='sendertype')


def upgrade() -> None:
    op.create_table(
        'faq_articles',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('tags', sa.String(length=300), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default='true'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
    )

    op.add_column(
        'support_tickets',
        sa.Column('ai_enabled', sa.Boolean(), nullable=False, server_default='true'),
    )

    sender_type_enum.create(op.get_bind(), checkfirst=True)
    op.add_column(
        'support_messages',
        sa.Column('sender_type', sender_type_enum, nullable=False, server_default='CUSTOMER'),
    )
    # Every existing message's is_staff already encodes CUSTOMER-vs-STAFF
    # correctly (no AI messages exist before this feature) - backfill
    # sender_type from it instead of leaving every old row defaulted to
    # CUSTOMER regardless of who actually wrote it.
    op.execute("UPDATE support_messages SET sender_type = 'STAFF' WHERE is_staff = true")


def downgrade() -> None:
    op.drop_column('support_messages', 'sender_type')
    sender_type_enum.drop(op.get_bind(), checkfirst=True)
    op.drop_column('support_tickets', 'ai_enabled')
    op.drop_table('faq_articles')
