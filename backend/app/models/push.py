"""FR-N01..N03: push notifications to the customer mobile app (Firebase
Cloud Messaging).

`PushDevice` is one app install's FCM registration token, owned by the
signed-in customer who registered it. `PushNotification` is one notification
as the customer sees it in the app's inbox AND the record of its delivery:
`user_id` set = for that customer only; null = a broadcast to everyone.

`dedupe_key` makes the automatic package alerts (expiry / low data) fire
once per eSIM per threshold: the unique index is what guarantees it, not a
read-then-write check, so two overlapping scheduler runs can't double-send.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String, Text
from app.core.database import Base

# Plain strings (see adapter_order.py's reasoning): new kinds need no migration.
PUSH_KINDS = ("ADMIN", "EXPIRY", "LOW_DATA")
PUSH_PLATFORMS = ("android", "ios")


class PushDevice(Base):
    __tablename__ = "push_devices"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    # FCM tokens are ~160 chars today; Google documents no maximum.
    token = Column(String(512), nullable=False, unique=True, index=True)
    platform = Column(String(10), nullable=False, default="android", server_default="android")
    app_version = Column(String(40), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    last_seen_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class PushNotification(Base):
    __tablename__ = "push_notifications"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    kind = Column(String(20), nullable=False, default="ADMIN", server_default="ADMIN", index=True)
    title = Column(String(120), nullable=False)
    body = Column(Text, nullable=False)
    # Opened by the app when the notification is tapped, e.g.
    # {"type": "esim", "esim_id": "<id>"} (opens /my-esims/<id>). Values are strings (FCM data must be).
    data = Column(JSON, nullable=True)
    esim_profile_id = Column(String(36), ForeignKey("esim_profiles.id", ondelete="SET NULL"), nullable=True)
    dedupe_key = Column(String(120), nullable=True, unique=True, index=True)
    sent_count = Column(Integer, nullable=False, default=0, server_default="0")
    failed_count = Column(Integer, nullable=False, default=0, server_default="0")
    created_by = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)
