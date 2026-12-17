import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, Boolean, DateTime, Enum, ForeignKey, Integer, Numeric, Text
from sqlalchemy.orm import relationship
from app.core.database import Base
import enum

class OrderStatus(str, enum.Enum):
    PENDING = "PENDING"
    PAID = "PAID"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"

class PaymentMethod(str, enum.Enum):
    WALLET = "WALLET"
    SHURJOPAY = "SHURJOPAY"
    MANUAL_BANK = "MANUAL_BANK"

class Order(Base):
    __tablename__ = "orders"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    order_no = Column(String(64), unique=True, index=True, nullable=False)
    buyer_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    beneficiary_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    product_id = Column(String(36), ForeignKey("products.id"), nullable=False)
    total_amount = Column(Numeric(18, 4), nullable=False)
    # Supplier cost of the product at the moment of purchase, so the sales
    # report's profit stays true after later cost or profit % changes.
    cost_amount = Column(Numeric(18, 4), nullable=True)
    # FR-M02: set only when a Day Pass was bought for a customer-chosen
    # number of days. The order's product row is the package's 7- or 15-day
    # variant, so these - not the product's own validity/data - are what
    # was actually bought, and what provisioning sends eSIM Access
    # (periodNum, with cost_amount above as the price). NULL = the product
    # exactly as listed (unchanged behaviour).
    day_pass_days = Column(Integer, nullable=True)
    day_pass_total_gb = Column(Numeric(10, 2), nullable=True)
    currency = Column(String(10), default="EUR")
    # A discount code applied at checkout. total_amount above is already net
    # of it - this is kept so the sales report can separate "we sold cheaper"
    # from "the product got cheaper", and so commission (calculated on
    # total_amount) is visibly on the discounted price.
    discount_code_id = Column(String(36), ForeignKey("discount_codes.id", ondelete="SET NULL"), nullable=True)
    # server_default so the NOT NULL holds for the orders that already exist.
    discount_amount = Column(Numeric(18, 4), default=0.0000, server_default="0", nullable=False)
    # How much of total_amount came out of the REWARD (promo credit) wallet.
    # Stored because a refund has to go back to the wallets that actually
    # paid - crediting a promo-funded order wholly to the main wallet would
    # turn non-withdrawable credit into withdrawable cash.
    reward_amount_used = Column(Numeric(18, 4), default=0.0000, server_default="0", nullable=False)
    payment_method = Column(Enum(PaymentMethod), nullable=False)
    status = Column(Enum(OrderStatus), default=OrderStatus.PENDING, nullable=False)
    is_reseller_order = Column(Boolean, default=False)
    reseller_commission_amount = Column(Numeric(18, 4), default=0.0000)
    # The agent behind the selling merchant, and what they earned. Snapshotted
    # onto the order so re-pointing a merchant to a different agent later
    # never rewrites who was paid for a past sale.
    agent_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    agent_commission_amount = Column(Numeric(18, 4), default=0.0000, server_default="0", nullable=False)
    # The slice of the merchant's commission that went to the agent instead.
    # Kept apart from agent_commission_amount because the two cost different
    # things: that one comes out of our margin, this one out of the merchant's
    # share, so profit reporting must be able to tell them apart.
    agent_bonus_amount = Column(Numeric(18, 4), default=0.0000, server_default="0", nullable=False)
    external_trx_id = Column(String(100), nullable=True)
    # Partner Reseller API only — the partner's own identifier for this
    # order, echoed back in GET /partner/orders/{id} and the webhook
    # payload so they can reconcile without storing our order_id first.
    partner_customer_reference = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    buyer = relationship("User", foreign_keys=[buyer_id])
    beneficiary = relationship("User", foreign_keys=[beneficiary_id])
    product = relationship("Product", back_populates="orders")
    esim_profile = relationship("ESIMProfile", uselist=False, back_populates="order")

class ESIMStatus(str, enum.Enum):
    ALLOCATED = "ALLOCATED"
    RELEASED = "RELEASED"
    INSTALLED = "INSTALLED"
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    # eSIM Access only. Set by the admin lifecycle actions in admin.py
    # (esim/suspend, esim/unsuspend, esim/revoke, esim/cancel), and by
    # telemetry (webhook or refresh) when eSIM Access itself reports the
    # eSIM cancelled/revoked/suspended/expired - e.g. after an action in
    # the eSIM Access console (esim_telemetry_svc.sync_profile_status).
    SUSPENDED = "SUSPENDED"
    REVOKED = "REVOKED"
    CANCELLED = "CANCELLED"

class ESIMProfile(Base):
    __tablename__ = "esim_profiles"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    order_id = Column(String(36), ForeignKey("orders.id"), unique=True, nullable=False)
    beneficiary_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    iccid = Column(String(30), unique=True, index=True, nullable=True)
    lpa_string = Column(Text, nullable=True)
    qr_code_data = Column(Text, nullable=True)
    qr_image_url = Column(String(500), nullable=True)
    smdp_address = Column(String(255), nullable=True)
    matching_id = Column(String(100), nullable=True)
    supplier_reference = Column(String(100), nullable=True)
    status = Column(Enum(ESIMStatus), default=ESIMStatus.ALLOCATED, nullable=False)
    # What the profile was before it became SUSPENDED (by an admin, or seen
    # in eSIM Access's own status - e.g. suspended from their console), so
    # un-suspending restores it instead of guessing. NULL when not suspended.
    status_before_suspend = Column(Enum(ESIMStatus), nullable=True)
    is_mock_fallback = Column(Boolean, default=False)
    # Public tracking link, sent in the delivery email. 128 bits of entropy,
    # deliberately NOT the profile id: VivaPe's own status page is keyed on a
    # sequential transaction id, so anyone can count upwards and read other
    # people's eSIMs. This exposes no more than the delivery email itself,
    # which already carries the QR code and the LPA string.
    share_token = Column(String(64), unique=True, index=True, nullable=True)
    # Validity runs from FIRST ACTIVATION, not from purchase — confirmed
    # against VivaPe's own status page and their usage API. Both stay NULL
    # until the customer installs the profile and telemetry tells us when
    # the clock actually started; computing them at purchase time made an
    # un-activated eSIM look expired while it was still perfectly usable.
    activated_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    # Set once the "how was your trip" reminder has gone out for this eSIM,
    # so the scheduler's sweep (expired in the last day) never re-sends it
    # on a later run. Never cleared.
    trip_feedback_sent_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    order = relationship("Order", back_populates="esim_profile")
    telemetry = relationship("ESIMTelemetry", uselist=False, back_populates="esim_profile", cascade="all, delete-orphan")


class EsimTopupStatus(str, enum.Enum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class EsimTopup(Base):
    """Adding data to an ALREADY-DELIVERED eSIM - a wholly separate flow
    from buying one (Order/ESIMProfile above). No VivaPe equivalent exists
    (VivaPe has no top-up capability at all); currently only possible for
    supplier_reference == "esimaccess", since that's the only supplier
    whose API offers esim/topup (see esim_topup_svc.py).

    Unlike Order's provisioning, eSIM Access's own docs don't describe
    esim/topup as asynchronous - no orderNo to poll, just a success/fail
    response. The WALLET path charges and calls the supplier in one
    request; the SHURJOPAY path (same two-step shape as Order's gateway
    path) creates this row PENDING, redirects to checkout, and only calls
    the supplier once the gateway callback confirms payment - still never
    left PROCESSING across multiple polls the way an Order can be."""
    __tablename__ = "esim_topups"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    esim_profile_id = Column(String(36), ForeignKey("esim_profiles.id"), nullable=False, index=True)
    buyer_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    payment_method = Column(Enum(PaymentMethod), default=PaymentMethod.WALLET, nullable=False)
    # eSIM Access's own TOPUP_* packageCode, scoped to the base package by
    # esim/package/list?type=TOPUP - never shared with Product.supplier_package_code,
    # which is a wholly separate catalog namespace (see catalog_parsing.py).
    package_code = Column(String(100), nullable=False)
    title = Column(String(150), nullable=False)
    data_amount_gb = Column(Numeric(8, 2), nullable=False)
    validity_days = Column(Integer, nullable=False)
    cost_price = Column(Numeric(18, 4), nullable=False)
    retail_price = Column(Numeric(18, 4), nullable=False)
    currency = Column(String(3), nullable=False)
    status = Column(Enum(EsimTopupStatus), default=EsimTopupStatus.PENDING, nullable=False)
    # Same role as Order.reward_amount_used - how much of retail_price came
    # from non-withdrawable reward credit, so a failed top-up's refund
    # returns to the wallet that actually paid it.
    reward_amount_used = Column(Numeric(18, 4), default=0, nullable=False)
    # The transactionId sent to esim/topup - this record's own id, mirroring
    # how checkout_svc.py's eSIM Access branch reuses order.id so a retry of
    # the SAME attempt is naturally idempotent on eSIM Access's side.
    external_trx_id = Column(String(50), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    completed_at = Column(DateTime(timezone=True), nullable=True)
