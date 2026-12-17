"""Support tickets: a customer's thread with the support team.

Status is driven by who spoke last rather than set by hand, because the one
question staff actually need answered is "which of these is waiting on me".
A customer replying to a resolved ticket reopens it, so a problem that comes
back doesn't quietly disappear from the queue.

Attachments are stored like KYC documents and payout proofs - private filenames
on disk, served only through an authenticated endpoint - because a customer
troubleshooting an eSIM will photograph a screen showing their own details.
"""
import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, Enum, ForeignKey, Integer, String, Table, Text
from sqlalchemy.orm import relationship

from app.core.database import Base


class TicketStatus(str, enum.Enum):
    OPEN = "OPEN"            # waiting on support
    ANSWERED = "ANSWERED"    # support replied, waiting on the customer
    RESOLVED = "RESOLVED"    # support considers it done
    CLOSED = "CLOSED"        # closed by the customer, or after resolution


class TicketCategory(str, enum.Enum):
    ESIM = "ESIM"
    PAYMENT = "PAYMENT"
    REFUND = "REFUND"
    ACCOUNT = "ACCOUNT"
    PARTNER = "PARTNER"
    OTHER = "OTHER"


class SenderType(str, enum.Enum):
    """Explicit, additive alongside the existing `is_staff` bool (FR-C507)
    - kept rather than replaced so nothing that already reads `is_staff`
    (serialize_message, the existing staff/customer branching) breaks;
    the two are always set together in post_message(), never drift
    independently."""
    CUSTOMER = "CUSTOMER"
    STAFF = "STAFF"
    AI = "AI"


class MessageType(str, enum.Enum):
    """Explicit, not inferred from a non-null shared_*_id - see
    docs/Rules.md. TEXT is the default for every existing and ordinary
    message; a chat message can still carry file attachments regardless
    of its type."""
    TEXT = "TEXT"
    ORDER_SHARE = "ORDER_SHARE"
    PRODUCT_SHARE = "PRODUCT_SHARE"
    # Several packages in one message (FR-C514) - the AI answering "show me
    # Bangladesh packages" with every matching card in one bubble, instead
    # of one PRODUCT_SHARE message per package flooding the thread.
    PRODUCT_LIST = "PRODUCT_LIST"


# The packages a PRODUCT_LIST message carries, in display order. A link
# table rather than a JSON array so the cards stay live (current price,
# current availability) instead of a snapshot from when the message was
# sent. A deleted product just drops out of the list - the message itself
# stays readable, same spirit as shared_product_id's ON DELETE SET NULL.
support_message_products = Table(
    "support_message_products",
    Base.metadata,
    Column("message_id", String(36), ForeignKey("support_messages.id", ondelete="CASCADE"), primary_key=True),
    Column("product_id", String(36), ForeignKey("products.id", ondelete="CASCADE"), primary_key=True),
    Column("position", Integer, nullable=False, default=0),
)


class SupportTicket(Base):
    __tablename__ = "support_tickets"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # Quotable in an email subject, which is what keeps a mail thread together.
    reference = Column(String(24), unique=True, nullable=False, index=True)
    # Nullable since FR-C401 (guest chat): a ticket is owned by exactly one
    # of user_id/guest_token, never both, never neither - enforced by the
    # CheckConstraint below, not just by convention in the service layer.
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    # A bare UUID minted by POST /support/guest/session, never a cookie-
    # backed session - see docs/Architecture.md "Guest chat". NOT unique -
    # exactly like user_id, one guest identity can own many tickets.
    guest_token = Column(String(36), nullable=True, index=True)
    # Settable mid-conversation (not required to start chatting) - lets
    # staff/the AI assistant follow up by email even though the visitor
    # never created an account.
    guest_email = Column(String(255), nullable=True)

    subject = Column(String(200), nullable=False)
    category = Column(Enum(TicketCategory), default=TicketCategory.OTHER, nullable=False)
    status = Column(Enum(TicketStatus), default=TicketStatus.OPEN, nullable=False, index=True)

    # Optional link to the order the customer is complaining about, so staff
    # don't have to ask for it.
    order_id = Column(String(36), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)

    assigned_to_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    # FR-C509/C510: true until a staff member actually replies (flips to
    # false in that same transaction, permanently - no auto-resume) or
    # the AI itself hits a guardrail trigger (refund/cancel/dispute/order
    # status - flips immediately, before staff ever look). Only
    # FR-C511's explicit staff action turns it back on - see Rules.md.
    ai_enabled = Column(Boolean, default=True, server_default="true", nullable=False)
    # Drives the queue ordering: oldest unanswered first.
    last_message_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False, index=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = relationship("User", foreign_keys=[user_id])
    assignee = relationship("User", foreign_keys=[assigned_to_id])
    messages = relationship(
        "SupportMessage", back_populates="ticket", cascade="all, delete-orphan",
        order_by="SupportMessage.created_at",
    )

    __table_args__ = (
        CheckConstraint(
            "(user_id IS NOT NULL) != (guest_token IS NOT NULL)",
            name="ck_support_tickets_owner_xor",
        ),
    )


class SupportMessage(Base):
    __tablename__ = "support_messages"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    ticket_id = Column(String(36), ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False, index=True)
    author_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Recorded at write time rather than derived from the author's role later:
    # a staff member's role can change, and that must not rewrite who was
    # speaking as support in an old thread.
    is_staff = Column(Boolean, default=False, nullable=False)
    # FR-C507, additive alongside is_staff above - see SenderType's own
    # docstring for why both exist rather than one replacing the other.
    sender_type = Column(Enum(SenderType), default=SenderType.CUSTOMER, server_default="CUSTOMER", nullable=False)
    body = Column(Text, nullable=False)
    message_type = Column(Enum(MessageType), default=MessageType.TEXT, server_default="TEXT", nullable=False)
    # Real-time chat: sharing an order or a package inline. Both ON DELETE
    # SET NULL - a message stays readable ("this item is no longer
    # available") even if what it referenced is later removed. Ownership is
    # enforced at write time in support_svc.py, not here - see docs/Rules.md
    # in the repo root (sender must own the order they're sharing; staff may
    # share any order; a product is public catalog data, shareable by anyone).
    shared_order_id = Column(String(36), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True)
    shared_product_id = Column(String(36), ForeignKey("products.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)

    ticket = relationship("SupportTicket", back_populates="messages")
    attachments = relationship("SupportAttachment", back_populates="message", cascade="all, delete-orphan")
    shared_order = relationship("Order", foreign_keys=[shared_order_id])
    shared_product = relationship("Product", foreign_keys=[shared_product_id])
    # PRODUCT_LIST only. viewonly: rows are written explicitly (with their
    # position) by support_svc.post_message, never through this collection.
    shared_products = relationship(
        "Product", secondary=support_message_products,
        order_by=support_message_products.c.position, viewonly=True,
    )


class SupportAttachment(Base):
    __tablename__ = "support_attachments"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    message_id = Column(String(36), ForeignKey("support_messages.id", ondelete="CASCADE"), nullable=False, index=True)
    # Filename on disk only, resolved against settings.SUPPORT_UPLOADS_DIR.
    stored_filename = Column(String(255), nullable=False)
    original_name = Column(String(255), nullable=False)
    content_type = Column(String(100), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    message = relationship("SupportMessage", back_populates="attachments")


def new_reference() -> str:
    return f"TKT-{datetime.now(timezone.utc).strftime('%y%m%d')}-{uuid.uuid4().hex[:5].upper()}"
