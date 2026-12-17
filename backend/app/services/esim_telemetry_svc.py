"""Live eSIM telemetry: data used, install state, and the real validity window.

For a VivaPe eSIM, this comes from two calls - esim/usage and
esim/device-info - merged into one cached snapshot. For an eSIM Access
eSIM, esim/query returns everything in one call (iccid, LPA, esimStatus/
smdpStatus, and - per the reference doc's confirmed response shape -
totalVolume/orderUsage/totalDuration/expiredTime), so there is no
separate "device info" call to make; see _fetch_esimaccess below.

The important correction this service makes: an eSIM's validity runs from
FIRST ACTIVATION, not from purchase. VivaPe reports `start_date` as the moment
the profile first attached and `end_date` as validity days after that, and
returns a long coupon window for a profile nobody has installed yet. So
ESIMProfile.activated_at/expires_at are filled in from here once the customer
installs, and stay NULL until then. The same principle is applied to eSIM
Access's response even though it has no separate start_date field: an
expiredTime is only trusted once esimStatus confirms the eSIM is actually
in use, never for a freshly-issued, uninstalled profile.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.models.catalog import Product
from app.models.esim_telemetry import ESIMTelemetry
from app.models.order import ESIMProfile, ESIMStatus, Order
from app.services import day_pass_svc
from app.services.esimaccess_adapter import ESIMAccessAdapter
from app.services.vivape_adapter import VivaPeAdapter

logger = get_logger(__name__)

# How long a snapshot is served before a page view refetches it.
TTL = timedelta(minutes=5)
# Floor between forced refreshes of the same eSIM. A forced refresh makes
# VivaPe poll the upstream carrier, so the button can't be a load generator.
FORCE_COOLDOWN = timedelta(seconds=45)

# VivaPe is inconsistent about timestamps across its endpoints: user/profile
# returns an ISO string with a real offset ("...T13:31:32+01:00"), their
# published collection shows a UTC "Z", and the eSIM diagnostics endpoints
# hand back the upstream carrier's own naive strings ("2026-09-26 18:47:19").
#
# The previous version of this function sliced every value to [:19], which
# threw away the offset when there was one and stamped the result UTC. An
# activation an hour or eight hours out is not a rounding detail: it is what a
# customer compares against their landing time, so it is read as the system
# being wrong about their eSIM.
#
# So: honour whatever offset the string carries, and only fall back to an
# assumed zone when it genuinely has none. That assumption is configurable
# because it belongs to whoever is upstream of VivaPe, not to us.
_NAIVE_TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")


def _supplier_tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.SUPPLIER_TIMEZONE)
    except Exception:
        logger.warning("unknown_supplier_timezone", configured=settings.SUPPLIER_TIMEZONE)
        return ZoneInfo("UTC")


def _parse_ts(value) -> Optional[datetime]:
    """Parse a supplier timestamp into an aware UTC datetime.

    Returns None for anything unparseable rather than guessing, so a bad value
    surfaces as a missing activation date instead of a plausible wrong one.
    """
    if not value or not isinstance(value, str):
        return None

    text = value.strip()
    parsed: Optional[datetime] = None

    # fromisoformat handles "Z", "+01:00" and fractional seconds on 3.11.
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        for fmt in _NAIVE_TS_FORMATS:
            try:
                parsed = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue

    if parsed is None:
        return None

    if parsed.tzinfo is None:
        # No offset: the string is local time somewhere upstream of us.
        parsed = parsed.replace(tzinfo=_supplier_tz())

    return parsed.astimezone(timezone.utc)


def _as_int(value) -> int:
    try:
        return int(Decimal(str(value)))
    except Exception:
        return 0


def _as_decimal(value) -> Decimal:
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except Exception:
        return Decimal("0")


def _merge(usage: dict | None, device: dict | None) -> dict:
    """The two responses reduced to the fields the UI and support actually use."""
    usage = usage if isinstance(usage, dict) else {}
    device = device if isinstance(device, dict) else {}

    history = device.get("history")
    daily = usage.get("daily_breakdown")

    return {
        "data_used_bytes": _as_int(usage.get("total_bytes")),
        "data_used_mb": _as_decimal(usage.get("total_mb")),
        "status_code": usage.get("esim_status_code") if isinstance(usage.get("esim_status_code"), int) else None,
        "status_text": (usage.get("esim_status_text") or None),
        "smdp_status": None,  # an eSIM Access concept; VivaPe has no equivalent
        "is_installed": bool(device.get("is_installed")),
        "device_model": device.get("device_model") or None,
        "eid": device.get("eid") or None,
        "activated_at": _parse_ts(usage.get("start_date")),
        "expires_at": _parse_ts(usage.get("end_date")),
        "history": history if isinstance(history, list) else [],
        "daily_breakdown": daily if isinstance(daily, list) else [],
        # VivaPe has no equivalent of a top-up changing the total after
        # purchase - Product.data_amount_gb/validity_days are already
        # correct and never need overriding here.
        "total_volume_bytes": None,
        "total_duration_days": None,
    }


# eSIM Access status values. Every one marked (live) was seen in real
# esim/query responses logged on beta (supplier_transaction_logs,
# 2026-12-08); the rest are named in eSIM Access's help article "What does
# each eSIM status mean" but haven't been seen here yet.
#
# esimStatus - the data plan:
#   GOT_RESOURCE (live)  New, or Onboard if smdpStatus says it's on a phone
#   IN_USE (live)        In use: the plan is running
#   USED_UP (live)       all data used
#   USED_EXPIRED (live)  expired after being used
#   UNUSED_EXPIRED       expired without ever being used
#   CANCEL (live)        cancelled and refunded
#   SUSPENDED            stopped for now
#   REVOKED (live)       closed by eSIM Access, no refund
# smdpStatus - the profile on the phone:
#   RELEASED (live)      ready to download, not installed
#   DOWNLOAD (live)      being downloaded
#   INSTALLATION (live)  installed
#   ENABLED (live)       installed and switched on
#   DISABLED (live)      installed but switched off
#   DELETED (live)       removed from the phone
ESIMACCESS_ON_DEVICE = frozenset({"INSTALLATION", "ENABLED", "DISABLED"})
# The plan has started (first network use), so activateTime/expiredTime
# describe a real validity window.
ESIMACCESS_PLAN_STARTED = frozenset({"IN_USE", "USED_UP", "USED_EXPIRED"})
_ESIMACCESS_LABELS = {
    "IN_USE": "In use",
    "USED_UP": "Data used up",
    "USED_EXPIRED": "Expired",
    "UNUSED_EXPIRED": "Expired",
    "CANCEL": "Cancelled",
    "SUSPENDED": "Suspended",
    "REVOKED": "Revoked",
}


def esimaccess_label(esim_status: Optional[str], smdp_status: Optional[str]) -> Optional[str]:
    """The customer-facing name, using eSIM Access's own console terms."""
    if esim_status == "GOT_RESOURCE":
        if smdp_status in ESIMACCESS_ON_DEVICE:
            return "Onboard"
        if smdp_status == "DELETED":
            return "Removed from phone"
        return "Not installed yet"
    return _ESIMACCESS_LABELS.get(esim_status or "")


def _merge_esimaccess(entry: dict | None) -> dict:
    """One entry from eSIM Access's esim/query obj.esimList[] (see
    checkout_svc.py's _extract_esimaccess_details for the same `ac`/LPA
    parsing already proven against a real purchase). Confirmed live
    fields are iccid/ac/esimStatus/smdpStatus (reference doc §4.2); the
    usage fields (totalVolume, orderUsage, totalDuration, durationUnit,
    expiredTime, activateTime, installationTime) are confirmed live
    `[LIVE-CONFIRMED-2026-11-12]` - a real SupplierTransactionLog row
    for this project's own account, not the doc's worked example.

    No device-brand/model/type equivalent exists on THIS (the public
    Partner) API, confirmed by diffing that same real esim/query
    response against the eSIM Access console's own internal, session-
    authenticated management API (a separate, undocumented endpoint:
    allianceApi/v1/manager/hedy/order/listEsim), which DOES carry
    deviceBrand/deviceModel/deviceType for the same eSIM - that data
    exists on eSIM Access's side, it's simply not exposed to partner
    API integrations at all. EID, by contrast, IS present on esim/query
    and was previously (wrongly) hardcoded to None here."""
    entry = entry if isinstance(entry, dict) else {}

    order_usage = entry.get("orderUsage")
    used_bytes = _as_int(order_usage) if order_usage is not None else 0

    esim_status = entry.get("esimStatus") or None
    smdp_status = entry.get("smdpStatus") or None
    # eSIM Access reports two independent states (their help article "What
    # does each eSIM status mean", 2026-01-09): esimStatus is the data plan
    # (has it started?), smdpStatus is the profile on the phone (is it
    # there?). Reading only esimStatus showed "Not installed yet" for an
    # eSIM sitting installed on a phone with no data used yet - what eSIM
    # Access's own console calls "Onboard" (GOT_RESOURCE + INSTALLATION/
    # ENABLED/DISABLED: 31 such responses logged on beta by 2026-12-08).
    is_activated = esim_status in ESIMACCESS_PLAN_STARTED
    is_installed = smdp_status in ESIMACCESS_ON_DEVICE or (is_activated and smdp_status != "DELETED")

    # The validity clock runs from first network use (activateTime), not
    # from install: an Onboard eSIM has no real window yet.
    expires_at = _parse_ts(entry.get("expiredTime")) if is_activated else None
    # activateTime is a real, confirmed-live field - not derived by
    # walking totalDuration back from expiredTime as an earlier version
    # of this function did before a real account's own esim/query
    # response surfaced it. installationTime also exists (when the
    # profile was downloaded) but activateTime (first network
    # connection) is the one that matches this project's "validity
    # starts on first use, not on install" rule already established for
    # VivaPe.
    activated_at = _parse_ts(entry.get("activateTime")) if is_activated else None

    return {
        "data_used_bytes": used_bytes,
        "data_used_mb": _as_decimal(Decimal(used_bytes) / Decimal(1024 * 1024)) if used_bytes else Decimal("0"),
        # For eSIM Access, status_code means "the plan has started" - the
        # validity window is real - and nothing else (see _activated).
        "status_code": 1 if is_activated else 0,
        "status_text": esim_status,
        "smdp_status": smdp_status,
        "is_installed": is_installed,
        "device_model": None,
        "eid": entry.get("eid") or None,
        "activated_at": activated_at,
        "expires_at": expires_at,
        "history": [],
        "daily_breakdown": [],
        # The REAL current total - confirmed live (same account,
        # 2026-11-12) to grow after a top-up: a 1GB/7Days purchase
        # topped up once became totalVolume 2GB/totalDuration 14 here,
        # while Product.data_amount_gb/validity_days stay frozen at the
        # original 1GB/7Days forever. Always present on a real response
        # (not gated on is_installed - an un-activated eSIM still has a
        # real total, it just has no activation window yet).
        "total_volume_bytes": _as_int(entry.get("totalVolume")) if entry.get("totalVolume") is not None else None,
        "total_duration_days": (
            _as_int(entry.get("totalDuration"))
            if entry.get("totalDuration") is not None and entry.get("durationUnit") == "DAY"
            else None
        ),
    }


def _activated(is_installed, status_code, supplier: Optional[str]) -> bool:
    """Whether the plan's validity window is real yet.

    VivaPe: an installed profile is an active one. It reports a long coupon
    window and status 0/"Unknown" for one nobody has installed, so its
    end_date must not be mistaken for the plan's expiry.
    eSIM Access: installed is not enough - an "Onboard" eSIM is on the phone
    but its plan starts on first network use, so only status_code (set from
    esimStatus) counts."""
    if supplier == "esimaccess":
        return bool(status_code)
    return bool(is_installed) or bool(status_code)


def _is_activated(merged: dict, supplier: Optional[str] = None) -> bool:
    return _activated(merged["is_installed"], merged["status_code"], supplier)


async def _fetch(db: AsyncSession, profile: ESIMProfile, product: Product, trx_id, refresh: bool) -> dict:
    if product.supplier_reference == "esimaccess":
        # One call carries everything (reference doc §4.3) - no separate
        # "refresh" concept the way VivaPe's usage call has one, since
        # esim/query has no cache of its own to bypass.
        result = await ESIMAccessAdapter.query_esim(db, order_no=profile.supplier_reference, iccid=profile.iccid)
        esim_list = (result or {}).get("esimList") or []
        return _merge_esimaccess(esim_list[0] if esim_list else None)

    usage = await VivaPeAdapter.get_esim_usage(db, trx_id=trx_id, iccid=profile.iccid, refresh=refresh)
    device = await VivaPeAdapter.get_esim_device_info(db, trx_id=trx_id, iccid=profile.iccid)
    return _merge(usage, device)


async def get_telemetry(
    db: AsyncSession, profile: ESIMProfile, product: Product, order: Optional[Order] = None, *, force: bool = False
) -> Optional[ESIMTelemetry]:
    """The cached snapshot, refreshed when stale or when a human asked.

    Never raises for a supplier problem: a failed fetch keeps the previous
    snapshot and records `fetch_error`, because the moment VivaPe is down is
    exactly when someone is trying to look at an eSIM. Caller need not commit;
    this commits its own write.
    """
    row = (await db.execute(
        select(ESIMTelemetry).where(ESIMTelemetry.esim_profile_id == profile.id)
    )).scalar_one_or_none()

    now = datetime.now(timezone.utc)
    if row is not None:
        age = now - row.fetched_at if row.fetched_at else TTL
        if force:
            # Only a previous FORCED poll throttles this one, so pressing
            # Refresh right after opening the page still works.
            since_forced = now - row.last_forced_at if row.last_forced_at else None
            if since_forced is not None and since_forced < FORCE_COOLDOWN:
                return row
        elif age < TTL and not row.fetch_error:
            return row

    trx_id = profile.supplier_reference or (order.external_trx_id if order else None)
    if not trx_id and not profile.iccid:
        return row

    try:
        merged = await _fetch(db, profile, product, trx_id, refresh=force)
    except Exception as e:
        logger.warning("esim_telemetry_fetch_failed", esim_profile_id=profile.id, error=str(e))
        if row is None:
            row = ESIMTelemetry(esim_profile_id=profile.id)
            db.add(row)
        row.fetched_at = now
        if force:
            row.last_forced_at = now
        row.fetch_error = str(e)[:500]
        await db.commit()
        await db.refresh(row)
        return row

    # Before this fetch overwrites it: was the eSIM on a phone last time?
    was_installed = bool(row is not None and row.is_installed)
    if row is None:
        row = ESIMTelemetry(esim_profile_id=profile.id)
        db.add(row)

    for field, value in merged.items():
        setattr(row, field, value)
    row.fetched_at = now
    if force:
        row.last_forced_at = now
    row.fetch_error = None

    # Promote the real validity window onto the profile once the customer has
    # actually installed it - that is the only point at which these are known.
    if _is_activated(merged, product.supplier_reference):
        if merged["activated_at"]:
            profile.activated_at = merged["activated_at"]
        if merged["expires_at"]:
            profile.expires_at = merged["expires_at"]

    if product.supplier_reference == "esimaccess":
        before = profile.status
        if sync_profile_status(profile, merged["status_text"]):
            logger.info(
                "esim_profile_status_synced_from_supplier", esim_profile_id=profile.id,
                esim_status=merged["status_text"], before=before.value, after=profile.status.value,
            )
        # On every CANCEL answer, not only when the status changes: a profile
        # that became CANCELLED before refunds existed (or whose refund didn't
        # commit) must still get one. refund_cancelled_esim does nothing once
        # the order is no longer COMPLETED, so repeating this is safe.
        if merged["status_text"] == "CANCEL" and profile.status == ESIMStatus.CANCELLED and never_installed(
            profile, was_installed=was_installed, is_installed=merged["is_installed"],
            smdp_status=merged["smdp_status"],
        ):
            # Local import: checkout_svc is the refund funnel and imports
            # far more than this module should load at import time.
            from app.services.checkout_svc import refund_cancelled_esim
            cancelled_order = order if order is not None else await db.get(Order, profile.order_id)
            if cancelled_order is not None:
                await refund_cancelled_esim(db, cancelled_order, source="esimaccess_status")

    await db.commit()
    await db.refresh(row)
    return row


# eSIM Access esimStatus -> the profile's own status. An eSIM cancelled,
# revoked, suspended or expired in the eSIM Access console (or by eSIM
# Access itself) only ever reached the telemetry row, so My eSIMs kept
# saying RELEASED; only the admin endpoints set profile.status before.
_ESIMACCESS_PROFILE_STATUS = {
    "CANCEL": ESIMStatus.CANCELLED,
    "REVOKED": ESIMStatus.REVOKED,
    "SUSPENDED": ESIMStatus.SUSPENDED,
    "USED_EXPIRED": ESIMStatus.EXPIRED,
    "UNUSED_EXPIRED": ESIMStatus.EXPIRED,
}
# Back in service: a SUSPENDED profile goes back to what it was before.
_ESIMACCESS_IN_SERVICE = {"IN_USE": ESIMStatus.ACTIVE, "GOT_RESOURCE": ESIMStatus.RELEASED}


def never_installed(profile: ESIMProfile, *, was_installed: bool, is_installed: bool, smdp_status: Optional[str]) -> bool:
    """The owner's refund rule for a cancelled eSIM (2026-12-08): refund
    only one that never reached a phone. Any sign it did rules it out: on
    a phone now or at the last snapshot, removed from one (DELETED), or a
    plan that started (activated_at)."""
    return not (was_installed or is_installed or smdp_status == "DELETED" or profile.activated_at)


def sync_profile_status(profile: ESIMProfile, esim_status: Optional[str]) -> bool:
    """Persist what eSIM Access reports onto profile.status. Returns True
    if it changed. eSIM Access is the source of truth for these: they are
    states of the eSIM itself, whoever caused them.

    Only SUSPENDED is ever undone, and only by IN_USE/GOT_RESOURCE: it
    goes back to the status saved when it was suspended, or, for a profile
    suspended before that was saved, the plain meaning of the new state
    (IN_USE -> ACTIVE, GOT_RESOURCE -> RELEASED). Cancelled, revoked and
    expired are final: an older or lagging "in service" answer never
    brings them back. Anything else (USED_UP, unknown values, no answer)
    leaves the status alone."""
    target = _ESIMACCESS_PROFILE_STATUS.get(esim_status or "")
    if target is not None:
        if profile.status == target:
            return False
        if target == ESIMStatus.SUSPENDED:
            profile.status_before_suspend = profile.status
        profile.status = target
        return True
    if esim_status in _ESIMACCESS_IN_SERVICE and profile.status == ESIMStatus.SUSPENDED:
        profile.status = profile.status_before_suspend or _ESIMACCESS_IN_SERVICE[esim_status]
        profile.status_before_suspend = None
        return True
    return False


async def refresh_by_iccid_or_order_no(
    db: AsyncSession, *, iccid: Optional[str] = None, order_no: Optional[str] = None,
) -> bool:
    """Called from the eSIM Access webhook receiver for ESIM_STATUS,
    DATA_USAGE and VALIDITY_USAGE events - never trusts the webhook
    payload's own status/usage fields (same discipline as ShurjoPay's
    IPN handler in payments.py), just uses iccid/orderNo to find the
    right profile and then re-fetches the authoritative state from
    esim/query via the normal forced-refresh path. Returns False (not an
    error) for a profile this project has no record of - a webhook can
    arrive for an eSIM from before this project tracked something, or
    with a typo'd/stale identifier, and that must not look like a crash
    in the logs every other failure mode here would."""
    profile = None
    if iccid:
        profile = (await db.execute(select(ESIMProfile).where(ESIMProfile.iccid == iccid))).scalar_one_or_none()
    if profile is None and order_no:
        order = (await db.execute(select(Order).where(Order.external_trx_id == order_no))).scalar_one_or_none()
        if order:
            profile = (await db.execute(
                select(ESIMProfile).where(ESIMProfile.order_id == order.id)
            )).scalar_one_or_none()
    if profile is None:
        return False

    order = (await db.execute(select(Order).where(Order.id == profile.order_id))).scalar_one_or_none()
    if order is None:
        return False
    product = (await db.execute(select(Product).where(Product.id == order.product_id))).scalar_one_or_none()
    if product is None:
        return False

    await get_telemetry(db, profile, product, order, force=True)
    return True


def data_allowance_mb(product: Product, row: Optional[ESIMTelemetry] = None) -> Optional[Decimal]:
    """The plan's size in MB, or None for unlimited - which has no remaining
    figure to show and must not be rendered as a full progress bar.

    Prefers row.total_volume_bytes (the REAL current total, which a
    top-up can grow past the original purchase - see ESIMTelemetry's own
    comment) over Product.data_amount_gb, which never changes after
    purchase and goes stale the moment a top-up happens."""
    if product.is_unlimited:
        return None
    if row is not None and row.total_volume_bytes is not None:
        return (Decimal(row.total_volume_bytes) / Decimal(1024 * 1024)).quantize(Decimal("0.01"))
    if product.data_amount_gb is None:
        return None
    return (Decimal(str(product.data_amount_gb)) * Decimal("1024")).quantize(Decimal("0.01"))


# Only 0 (never installed) and 1 (Active) have been observed from VivaPe. The
# label is taken from their response; this only supplies wording for the case
# where they send nothing at all.
def status_label(row: Optional[ESIMTelemetry], profile: ESIMProfile, supplier: Optional[str] = None) -> str:
    if row is None:
        return "Not checked yet"
    if supplier == "esimaccess":
        label = esimaccess_label(row.status_text, row.smdp_status)
        if label:
            return label
    if row.is_installed or (row.status_code or 0) > 0:
        return row.status_text or "Active"
    return "Not installed yet"


def share_url(profile: ESIMProfile) -> Optional[str]:
    """The public tracking link sent in the delivery email."""
    if not profile.share_token:
        return None
    return f"{settings.FRONTEND_BASE_URL}/track/{profile.share_token}"


def serialize(
    row: Optional[ESIMTelemetry], profile: ESIMProfile, product: Product, order: Order, *, public: bool = False
) -> dict:
    """One shape for the customer page, the public tracking link, the merchant
    view and admin support.

    `public` strips the handset's hardware id (EID) from the carrier history
    and withholds the share link itself. Everything else is identical: the
    install details are the point of the link, and the delivery email carrying
    it already contains the QR code and the LPA string.
    """
    # FR-M02: a Day Pass bought for a chosen number of days shows what was
    # bought, not the listed 7/15-day row (supplier fields pass through).
    product = day_pass_svc.plan_for(order, product)
    allowance = data_allowance_mb(product, row)
    # Same reasoning as the allowance above: a top-up can grow the real
    # total validity past the original product's validity_days, which
    # never changes after purchase.
    validity_days = row.total_duration_days if row and row.total_duration_days is not None else product.validity_days
    used_mb = Decimal(str(row.data_used_mb)) if row and row.data_used_mb is not None else Decimal("0")
    remaining = None
    used_pct = None
    if allowance is not None and allowance > 0:
        remaining = max(Decimal("0"), allowance - used_mb)
        used_pct = float(min(Decimal("100"), (used_mb / allowance * Decimal("100")).quantize(Decimal("0.1"))))

    # Activation is decided by the profile being installed, never by the
    # presence of VivaPe's timestamps: for an uninstalled eSIM those describe
    # the long coupon window, and treating them as the plan's dates is exactly
    # the mistake this whole change exists to fix.
    row_activated = bool(row and _activated(row.is_installed, row.status_code, product.supplier_reference))
    installed = bool(row.is_installed) if row else False
    activated = row_activated or bool(profile.activated_at)
    activated_at = profile.activated_at or (row.activated_at if row_activated else None)
    expires_at = profile.expires_at or (row.expires_at if row_activated else None)

    return {
        "esim_id": profile.id,
        "order_no": order.order_no,
        "purchased_at": order.created_at,
        "product": {
            "title": product.title_en,
            "validity_days": product.validity_days,
            "is_unlimited": bool(product.is_unlimited),
            "data_amount_gb": str(product.data_amount_gb) if product.data_amount_gb is not None else None,
        },
        "iccid": profile.iccid,
        "lpa_string": profile.lpa_string,
        "qr_code_data": profile.qr_code_data,
        "smdp_address": profile.smdp_address,
        "matching_id": profile.matching_id,
        "supplier_reference": profile.supplier_reference,
        # The product's own supplier, not profile.supplier_reference above
        # (which holds the supplier's own order/transaction id, not its
        # name) - lets a caller (e.g. the admin panel's lifecycle actions)
        # know whether esim/suspend|unsuspend|revoke|cancel|sendSms even
        # apply to this eSIM, without re-deriving it from the product.
        "supplier": product.supplier_reference,
        "esim_status": profile.status.value,
        "status": {
            "label": status_label(row, profile, product.supplier_reference),
            "code": row.status_code if row else None,
            "is_installed": installed,
            "is_activated": activated,
            "device_model": row.device_model if row else None,
            # The supplier's raw values (eSIM Access: esimStatus/smdpStatus),
            # for support staff; customers get `label`.
            "supplier_status": row.status_text if row else None,
            "supplier_smdp_status": row.smdp_status if row else None,
        },
        "usage": {
            "used_mb": str(used_mb),
            "used_bytes": int(row.data_used_bytes) if row and row.data_used_bytes else 0,
            "formatted": _format_data(used_mb),
            "allowance_mb": str(allowance) if allowance is not None else None,
            "remaining_mb": str(remaining) if remaining is not None else None,
            "remaining_formatted": _format_data(remaining) if remaining is not None else None,
            "used_pct": used_pct,
            "is_unlimited": bool(product.is_unlimited),
        },
        "validity": {
            "days": validity_days,
            "activated_at": activated_at,
            "expires_at": expires_at,
            # Said plainly, because it is the thing customers get wrong: the
            # clock starts on install, not at purchase.
            "note": (
                None if activated
                else (
                    f"Installed. Validity starts when it first connects to a mobile network — {validity_days} days from then."
                    if installed
                    else f"Validity starts when you install this eSIM — {validity_days} days from then."
                )
            ),
        },
        "share_url": None if public else share_url(profile),
        "history": _history(row, public),
        "daily_breakdown": (row.daily_breakdown or []) if row else [],
        "telemetry": {
            "fetched_at": row.fetched_at if row else None,
            "error": row.fetch_error if row else None,
            "available": row is not None and not (row.fetch_error and not row.fetched_at),
        },
    }


def _history(row: Optional[ESIMTelemetry], public: bool) -> list:
    events = (row.history or []) if row else []
    if not public:
        return events
    # The EID identifies the customer's physical handset and tells them
    # nothing useful, so it doesn't travel on a link that can be forwarded.
    return [{k: v for k, v in e.items() if k != "eid"} for e in events if isinstance(e, dict)]


def _format_data(mb: Optional[Decimal]) -> Optional[str]:
    if mb is None:
        return None
    mb = Decimal(str(mb))
    if mb >= Decimal("1024"):
        return f"{(mb / Decimal('1024')).quantize(Decimal('0.01'))} GB"
    return f"{mb.quantize(Decimal('0.01'))} MB"
