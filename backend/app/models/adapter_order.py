"""FR-A01: an order for the Triptel eSIM adapter (a removable eSIM card that
lets a phone without eSIM use Triptel eSIMs).

There is no adapter product, price or payment in the system: the customer
asks for one (from the app or the website), the team is emailed, and staff
confirm the price and delivery with the customer directly, then track the
order here. So this is a request record, not a sale: nothing in it touches a
wallet or the revenue figures.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text
from app.core.database import Base

# Plain strings, not a Postgres enum: staff may want more steps later and a
# string column needs no migration for that.
ADAPTER_ORDER_STATUSES = ("NEW", "CONFIRMED", "SHIPPED", "DELIVERED", "CANCELLED")
ADAPTER_ORDER_SOURCES = ("APP", "WEB")


class AdapterOrder(Base):
    __tablename__ = "adapter_orders"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    order_no = Column(String(20), unique=True, nullable=False, index=True)
    # Set when the customer was signed in; a guest can order too.
    user_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    full_name = Column(String(120), nullable=False)
    phone = Column(String(40), nullable=False)
    email = Column(String(255), nullable=True)
    address = Column(Text, nullable=False)
    quantity = Column(Integer, nullable=False, default=1)
    note = Column(Text, nullable=True)
    source = Column(String(10), nullable=False, default="WEB")
    status = Column(String(20), nullable=False, default="NEW", index=True)
    staff_note = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
