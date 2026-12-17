"""Staff-authored FAQ/known-issue articles - FR-C501. Plain content for
the AI assistant's keyword lookup (kb_svc.find_faq); no embedding, no
vector column - see docs/Architecture.md "AI assistant" and
DECISIONS.md, 2026-11-29.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, String, Text
from app.core.database import Base


class FaqArticle(Base):
    __tablename__ = "faq_articles"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    title = Column(String(200), nullable=False)
    body = Column(Text, nullable=False)
    # Free-text, comma-separated - matched the same way title/body are
    # (plain ILIKE, kb_svc.find_faq), not a normalized tag table. This
    # content set is small and staff-curated; a join table would be
    # overbuilding for it.
    tags = Column(String(300), nullable=True, default="")
    # A draft or retired article the AI should never surface - same
    # pattern as Product.is_active, not a delete (staff may want the
    # content back later without re-authoring it).
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
