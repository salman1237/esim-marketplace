"""Background eSIM fulfilment, and recovery of orders it never finished.

Checkout returns as soon as payment is taken; the supplier call (~10-30s)
runs here instead of inside the HTTP request.

That makes a failure mode possible that didn't exist before: a deploy or
crash kills the in-process background task after the customer has paid.
Without recovery such an order would sit in PROCESSING forever, money
taken and nothing delivered. recover_stuck_orders() closes that gap and
must always ship alongside the async checkout.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.logging import get_logger
from app.models.catalog import Product
from app.models.merchant import MerchantProfile
from app.models.order import Order, OrderStatus
from app.models.referral import ReferralEvent
from app.models.user import User
from app.services import push_events
from app.services.checkout_svc import (
    EsimNotReadyYet,
    provision_esim,
    distribute_commission,
    complete_from_supplier_trx,
    _refund_failed_order,
)
from app.services import day_pass_svc, esim_telemetry_svc, notify_svc, referral_svc
from app.services.email_svc import EmailService
from app.services.webhook_svc import deliver_webhook
from app.services.partner_customer import is_placeholder_customer

logger = get_logger(__name__)

# Provisioning takes ~10-30s even with a supplier retry, so an order still
# PROCESSING after this long has lost its background task.
STUCK_AFTER = timedelta(minutes=3)
# How long to keep retrying a supplier we can't reach before refunding.
GIVE_UP_AFTER = timedelta(minutes=60)


async def _send_confirmation(db, order: Order, product: Product, profile) -> None:
    # A Day Pass bought for a chosen number of days is described by what
    # was bought (FR-M02), not the listed 7/15-day row it was bought from.
    product = day_pass_svc.plan_for(order, product)
    buyer = (await db.execute(select(User).where(User.id == order.buyer_id))).scalar_one_or_none()
    # The platform's transaction alert. Sent regardless of whether the
    # recipient's delivery email can be addressed, because the sale happened
    # either way and the records should show it.
    #
    # Labelled in the base currency, not order.currency: every stored amount
    # is EUR (CLAUDE.md), but order.currency copies the product row's label,
    # and eSIM Access rows say "USD" - the sale alert read "6.2200 USD" for
    # an order charged as €6.22.
    notify_svc.transaction(
        order_no=order.order_no,
        buyer=buyer.username if buyer else "unknown",
        product=product.title_en,
        amount=f"{Decimal(str(order.total_amount or 0)):.2f}",
        currency=settings.BASE_CURRENCY,
        method=order.payment_method.value,
    )

    # The customer gets the eSIM. When a merchant bought it for them, the
    # merchant gets the same email too - they are the one the customer is
    # standing in front of, and they asked for it (2026-12-18: "the merchant
    # mail, the customer mail, triptel.com@gmail.com - all three"). The
    # business mailbox is the blind copy every email already carries.
    recipients: list[str] = []
    email = (await db.execute(select(User.email).where(User.id == order.beneficiary_id))).scalar_one_or_none()
    if email:
        recipients.append(email)
    if (
        buyer is not None and buyer.email and buyer.id != order.beneficiary_id
        and buyer.email.lower() not in {r.lower() for r in recipients}
    ):
        recipients.append(buyer.email)

    for to in recipients:
        try:
            await EmailService.send_order_confirmation(
                db, to, order.order_no, product.title_en, profile.iccid, profile.lpa_string,
                validity_days=product.validity_days,
                data_label="Unlimited" if product.is_unlimited else f"{product.data_amount_gb} GB",
                purchase_reference=profile.supplier_reference,
                purchased_at=order.created_at,
                # The customer may have no account at all (a merchant can buy on
                # their behalf), so the tracking link is how they follow their own
                # usage and expiry.
                status_url=esim_telemetry_svc.share_url(profile),
            )
        except Exception as e:
            logger.warning("order_confirmation_email_failed", order_id=order.id, to=to, error=str(e))


async def _finish(db, order: Order, product: Product, buyer: User, profile, *, email: bool = True) -> None:
    # Commission and referral rewards only on a sale that actually delivered -
    # a refunded order must not leave the merchant keeping commission, or a
    # referrer keeping promo credit, on it.
    if profile:
        await distribute_commission(db, order, Decimal(str(order.total_amount)), buyer)
        # Paid once per referred buyer: the unique constraint on
        # (referred_id, event) means every later order is a no-op, so this is
        # exactly "their first delivered purchase".
        try:
            await referral_svc.grant(db, buyer, ReferralEvent.FIRST_PURCHASE, order_id=order.id)
        except Exception as e:
            # A referral must never cost a customer their delivered eSIM.
            logger.warning("referral_first_purchase_grant_failed", order_id=order.id, error=str(e))
        await notify_esim_ready(db, order, product, profile)
    await db.commit()
    if profile and email:
        await _send_confirmation(db, order, product, profile)


async def notify_esim_ready(db, order: Order, product: Product, profile) -> None:
    """FR-N04: tells the eSIM's owner it is ready (a merchant or a partner
    may have bought it for them). Queued on `db`, so it goes out only once
    the caller commits. A partner order's unnamed placeholder customer can't
    sign in to see it, so it gets nothing."""
    if _is_partner_order(order):
        owner = await db.get(User, order.beneficiary_id)
        if not owner or is_placeholder_customer(owner):
            return
    # The profile's id is only assigned when it's flushed.
    if profile.id is None:
        await db.flush()
    push_events.esim_ready(
        db, user_id=order.beneficiary_id, order_id=order.id, order_no=order.order_no,
        profile_id=profile.id, product_title=day_pass_svc.plan_for(order, product).title_en,
    )


def _is_partner_order(order: Order) -> bool:
    # Partner API orders (POST /partner/orders) are delivered to the
    # merchant by webhook, not to the end customer by email.
    return order.order_no.startswith("PTR-")


# The event loop only holds weak references to tasks, so a fire-and-forget
# task can be garbage-collected mid-provisioning - after the customer paid.
_running: set[asyncio.Task] = set()


def start_fulfilment(order_id: str) -> None:
    """Runs fulfil_order in the background, keeping the task alive until
    it finishes. Call only after the paid order is committed."""
    task = asyncio.create_task(fulfil_order(order_id))
    _running.add(task)
    task.add_done_callback(_running.discard)


async def fulfil_order(order_id: str) -> None:
    """Provisions a PROCESSING order in its own session. A no-op for any
    other status, so it's safe to call twice for the same order."""
    async with AsyncSessionLocal() as db:
        try:
            order = (await db.execute(select(Order).where(Order.id == order_id))).scalar_one_or_none()
            if not order or order.status != OrderStatus.PROCESSING:
                return
            product = (await db.execute(select(Product).where(Product.id == order.product_id))).scalar_one()
            buyer = (await db.execute(select(User).where(User.id == order.buyer_id))).scalar_one()

            profile = await provision_esim(db, order, product, order.beneficiary_id, buyer.id, buyer.role.value)
            await _finish(db, order, product, buyer, profile)
        except Exception as e:
            logger.error("order_fulfilment_failed", order_id=order_id, error=str(e))


async def try_complete_order_from_webhook(order_no: str) -> bool:
    """eSIM Access's ORDER_STATUS webhook (reference doc §5) says a
    delivery that was already in flight is ready - this lets it finish the
    SAME still-PROCESSING order faster than the next polling cycle would,
    reusing complete_from_supplier_trx exactly as recover_stuck_orders
    does, never create_order again. A no-op (returns False) for an order
    that's already finished, not found, or not actually ready yet on a
    second look - the regular polling/recovery sweep remains the thing
    that eventually refunds a truly stuck order, so this never raises or
    refunds on its own."""
    async with AsyncSessionLocal() as db:
        order = (await db.execute(
            select(Order).where(Order.external_trx_id == order_no).with_for_update(skip_locked=True)
        )).scalar_one_or_none()
        if not order or order.status != OrderStatus.PROCESSING:
            return False
        product = (await db.execute(select(Product).where(Product.id == order.product_id))).scalar_one_or_none()
        buyer = (await db.execute(select(User).where(User.id == order.buyer_id))).scalar_one_or_none()
        if not product or not buyer:
            return False

        try:
            profile = await complete_from_supplier_trx(db, order, product, buyer.id, buyer.role.value)
        except Exception as e:
            logger.info("esimaccess_webhook_order_not_ready_yet", order_id=order.id, error=str(e))
            await db.rollback()
            return False

        partner = _is_partner_order(order)
        order_id = order.id  # read now: the rollback below expires `order`
        try:
            await _finish(db, order, product, buyer, profile, email=not partner)
        except IntegrityError:
            # Another path (the customer's order page polling, or the
            # recovery sweep) finished this same order a moment earlier and
            # its eSIM row won the unique order_id. The order is delivered;
            # that path also sent the emails. Seen live on ORD-7D46FB
            # (2026-12-18), where this surfaced as a 500 to eSIM Access.
            await db.rollback()
            logger.info("esimaccess_webhook_order_already_completed", order_id=order_id)
            return False
        if partner:
            merchant = (await db.execute(
                select(MerchantProfile).where(MerchantProfile.user_id == order.buyer_id)
            )).scalar_one_or_none()
            if merchant:
                await deliver_webhook(db, merchant, order, profile)
        return True


async def recover_stuck_orders() -> dict:
    """Finishes orders whose background task died.

    - external_trx_id set: VivaPe already charged, so fetch that existing
      eSIM - never buy again. If VivaPe can't be reached, retry on later
      runs, refunding only once GIVE_UP_AFTER has passed.
    - no external_trx_id: the task died before or during create-transaction
      and we can't tell whether VivaPe charged. Refund the customer and log
      it for manual review against VivaPe's dashboard.
    """
    now = datetime.now(timezone.utc)
    counts = {"recovered": 0, "refunded": 0, "deferred": 0}

    async with AsyncSessionLocal() as db:
        order_ids = (await db.execute(
            select(Order.id).where(Order.status == OrderStatus.PROCESSING, Order.updated_at < now - STUCK_AFTER)
        )).scalars().all()

    for order_id in order_ids:
        async with AsyncSessionLocal() as db:
            try:
                order = (await db.execute(
                    select(Order).where(Order.id == order_id).with_for_update(skip_locked=True)
                )).scalar_one_or_none()
                if not order or order.status != OrderStatus.PROCESSING:
                    continue
                product = (await db.execute(select(Product).where(Product.id == order.product_id))).scalar_one()
                buyer = (await db.execute(select(User).where(User.id == order.buyer_id))).scalar_one()

                if order.external_trx_id:
                    try:
                        profile = await complete_from_supplier_trx(db, order, product, buyer.id, buyer.role.value)
                    except Exception as e:
                        if now - order.updated_at < GIVE_UP_AFTER:
                            # Two very different reasons to retry, logged
                            # apart because "pending" is the supplier working
                            # normally and "unreachable" is not.
                            event = (
                                "recovery_esim_not_ready_will_retry"
                                if isinstance(e, EsimNotReadyYet)
                                else "recovery_supplier_unreachable_will_retry"
                            )
                            logger.warning(event, order_id=order.id, error=str(e))
                            await db.rollback()
                            counts["deferred"] += 1
                            continue
                        logger.error(
                            "recovery_gave_up_refunding_needs_admin_review",
                            order_id=order.id, trx_id=order.external_trx_id, error=str(e),
                        )
                        await _refund_failed_order(db, order, buyer.id, buyer.role.value)
                        profile = None
                else:
                    logger.error("recovery_no_supplier_trx_refunding_needs_admin_review", order_id=order.id)
                    await _refund_failed_order(db, order, buyer.id, buyer.role.value)
                    profile = None

                partner = _is_partner_order(order)
                await _finish(db, order, product, buyer, profile, email=not partner)
                if partner:
                    merchant = (await db.execute(
                        select(MerchantProfile).where(MerchantProfile.user_id == order.buyer_id)
                    )).scalar_one_or_none()
                    if merchant:
                        await deliver_webhook(db, merchant, order, profile)
                counts["recovered" if profile else "refunded"] += 1
            except Exception as e:
                logger.error("recovery_order_failed", order_id=order_id, error=str(e))

    return counts
