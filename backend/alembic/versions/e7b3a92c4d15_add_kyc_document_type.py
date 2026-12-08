"""add kyc_submissions.document_type

FR-M03: which identity document a KYC submission is. Every existing row
was an NID submission (it was the only kind there was), so the column is
added with server_default 'NID' - existing rows become NID, and an older
client that never sends the field keeps submitting NID.

Revision ID: e7b3a92c4d15
Revises: d4e8b1f07a39
Create Date: 2026-12-08 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e7b3a92c4d15'
down_revision: Union[str, None] = 'd4e8b1f07a39'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

document_type_enum = sa.Enum(
    'PASSPORT', 'NID', 'DRIVING_LICENSE', 'BIRTH_CERTIFICATE', 'OTHER', name='kycdocumenttype',
)


def upgrade() -> None:
    document_type_enum.create(op.get_bind(), checkfirst=True)
    op.add_column(
        'kyc_submissions',
        sa.Column('document_type', document_type_enum, nullable=False, server_default='NID'),
    )


def downgrade() -> None:
    op.drop_column('kyc_submissions', 'document_type')
    document_type_enum.drop(op.get_bind(), checkfirst=True)
