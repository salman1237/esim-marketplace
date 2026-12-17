"""esim_telemetry_svc.py's eSIM Access branch - before this, get_telemetry
always called VivaPeAdapter regardless of supplier, so an eSIM Access
customer's status page either errored or showed another eSIM's VivaPe
data. See esim_telemetry_svc.py's _merge_esimaccess for what's confirmed
live vs. read defensively from the reference doc's documented shape."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from app.models.catalog import Country, Product
from app.models.order import ESIMProfile, Order, OrderStatus, PaymentMethod
from app.services import esim_telemetry_svc
from app.services.esimaccess_adapter import ESIMAccessError
from conftest import register_and_login

pytestmark = pytest.mark.asyncio


async def _esimaccess_profile(client, db_session, iccid=None):
    user = await register_and_login(client, "telemetryuser")
    suffix = uuid.uuid4().hex[:6]
    country = Country(
        id=int(uuid.uuid4().int % 1_000_000_000), iso2=f"T{suffix.upper()}",
        name_en=f"Testland {suffix}", is_active=True,
    )
    db_session.add(country)
    await db_session.flush()

    product = Product(
        id=str(uuid.uuid4()), country_id=country.id, title_en=f"Testland {suffix} 1GB 7Days",
        data_amount_gb=Decimal("1.00"), validity_days=7, cost_price=Decimal("3.00"),
        retail_price=Decimal("4.00"), currency="USD", is_active=True,
        supplier_reference="esimaccess", supplier_package_code=f"PKG{suffix.upper()}",
    )
    db_session.add(product)
    await db_session.flush()

    order = Order(
        order_no=f"TST-{suffix}", buyer_id=user["user_id"], beneficiary_id=user["user_id"],
        product_id=product.id, total_amount=product.retail_price, payment_method=PaymentMethod.WALLET,
        status=OrderStatus.COMPLETED, external_trx_id=f"ORD{suffix.upper()}",
    )
    db_session.add(order)
    await db_session.flush()

    profile = ESIMProfile(
        order_id=order.id, beneficiary_id=order.beneficiary_id,
        iccid=iccid or f"8948{uuid.uuid4().hex[:14]}", supplier_reference=order.external_trx_id,
    )
    db_session.add(profile)
    await db_session.commit()
    return profile, order, product


async def test_telemetry_dispatches_to_esimaccess_not_vivape(client, db_session):
    profile, order, product = await _esimaccess_profile(client, db_session)

    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim",
        AsyncMock(return_value={"esimList": [{"iccid": profile.iccid, "esimStatus": "GOT_RESOURCE"}]}),
    ) as query_mock, patch.object(
        esim_telemetry_svc.VivaPeAdapter, "get_esim_usage", AsyncMock(),
    ) as vivape_usage_mock:
        await esim_telemetry_svc.get_telemetry(db_session, profile, product, order)

    query_mock.assert_awaited_once()
    _, kwargs = query_mock.call_args
    assert kwargs["order_no"] == profile.supplier_reference
    assert kwargs["iccid"] == profile.iccid
    vivape_usage_mock.assert_not_awaited()


async def test_in_use_status_marks_installed_and_reads_the_real_activation_time(client, db_session):
    """activateTime is a real, confirmed-live field (a SupplierTransactionLog
    row from this project's own account, 2026-11-12) - not derived by
    walking totalDuration back from expiredTime, which an earlier,
    unconfirmed version of this function did before that real response
    surfaced the actual field."""
    profile, order, product = await _esimaccess_profile(client, db_session)
    expired_time = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
    activate_time = datetime(2026, 11, 13, 6, 0, 0, tzinfo=timezone.utc)

    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim", AsyncMock(return_value={"esimList": [{
            "iccid": profile.iccid,
            "eid": "89033023525100100100039068590386",
            "esimStatus": "IN_USE",
            "smdpStatus": "ENABLED",
            "totalVolume": 1024 * 1024 * 1024,  # 1 GB
            "orderUsage": 200 * 1024 * 1024,    # 200 MB used
            "totalDuration": 7,
            "durationUnit": "DAY",
            "activateTime": activate_time.isoformat(),
            "expiredTime": expired_time.isoformat(),
        }]}),
    ):
        row = await esim_telemetry_svc.get_telemetry(db_session, profile, product, order)

    assert row.is_installed is True
    assert row.status_text == "IN_USE"
    assert row.data_used_mb == Decimal("200.00")
    assert row.expires_at == expired_time
    assert row.activated_at == activate_time
    assert row.eid == "89033023525100100100039068590386"
    await db_session.refresh(profile)
    assert profile.activated_at == activate_time
    assert profile.expires_at == expired_time


async def test_serialize_shows_the_real_total_after_a_topup_not_the_stale_product_total(client, db_session):
    """Confirmed live (2026-11-12): a 1GB/7Days purchase, topped up once,
    becomes totalVolume 2GB/totalDuration 14 in eSIM Access's own
    account - but Product.data_amount_gb/validity_days are frozen at
    the ORIGINAL 1GB/7Days forever. The storefront was showing the
    stale 1GB/7Days ("0.00 MB left of 1024.00 MB") instead of the real
    2GB/14Days total until this was fixed."""
    profile, order, product = await _esimaccess_profile(client, db_session)
    assert product.data_amount_gb == Decimal("1.00")
    assert product.validity_days == 7

    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim", AsyncMock(return_value={"esimList": [{
            "iccid": profile.iccid,
            "esimStatus": "IN_USE",
            "totalVolume": 2 * 1024 * 1024 * 1024,   # 2GB real total after a top-up
            "orderUsage": 1024 * 1024 * 1024,        # 1GB used
            "totalDuration": 14,                      # 7 (base) + 7 (top-up)
            "durationUnit": "DAY",
            "activateTime": "2026-11-11T12:06:00+00:00",
            "expiredTime": "2026-11-25T12:06:00+00:00",
        }]}),
    ):
        row = await esim_telemetry_svc.get_telemetry(db_session, profile, product, order)

    assert row.total_volume_bytes == 2 * 1024 * 1024 * 1024
    assert row.total_duration_days == 14

    data = esim_telemetry_svc.serialize(row, profile, product, order)
    assert data["usage"]["allowance_mb"] == "2048.00"
    assert data["usage"]["remaining_mb"] == "1024.00"
    assert data["validity"]["days"] == 14


async def test_an_unconfirmed_esim_status_is_not_assumed_installed(client, db_session):
    """GOT_RESOURCE means the order is ready to download (an ORDER_STATUS
    value per the reference doc, §5) - not that the profile has been
    installed. Only the confirmed-live "IN_USE" value marks the eSIM as
    activated; anything else must not claim a validity window that isn't
    real yet."""
    profile, order, product = await _esimaccess_profile(client, db_session)

    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim", AsyncMock(return_value={"esimList": [{
            "iccid": profile.iccid,
            "esimStatus": "GOT_RESOURCE",
            "totalVolume": 1024 * 1024 * 1024,
            "orderUsage": 0,
            "totalDuration": 7,
            "durationUnit": "DAY",
            "expiredTime": "2026-11-20T12:00:00+00:00",
        }]}),
    ):
        row = await esim_telemetry_svc.get_telemetry(db_session, profile, product, order)

    assert row.is_installed is False
    assert row.expires_at is None
    assert row.activated_at is None
    await db_session.refresh(profile)
    assert profile.activated_at is None
    assert profile.expires_at is None


async def test_empty_esim_list_is_handled_without_crashing(client, db_session):
    """esim/order is asynchronous (reference doc §4.2) - an empty esimList
    is a normal "not ready yet" state for a freshly-created profile whose
    iccid is already known from the order response but whose carrier
    record isn't queryable yet, not an error."""
    profile, order, product = await _esimaccess_profile(client, db_session)

    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim", AsyncMock(return_value={"esimList": []}),
    ):
        row = await esim_telemetry_svc.get_telemetry(db_session, profile, product, order)

    assert row is not None
    assert row.is_installed is False
    assert row.fetch_error is None


async def test_a_supplier_failure_keeps_the_previous_snapshot_and_records_the_error(client, db_session):
    profile, order, product = await _esimaccess_profile(client, db_session)
    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim",
        AsyncMock(side_effect=ESIMAccessError("eSIM Access business error: timeout")),
    ):
        row = await esim_telemetry_svc.get_telemetry(db_session, profile, product, order)

    assert row is not None
    assert "timeout" in row.fetch_error


# --- "Onboard": installed on a phone, no data used yet -------------------
# Every (esimStatus, smdpStatus) pair below was seen in real esim/query
# responses logged on beta (2026-12-08). eSIM Access's own console shows
# GOT_RESOURCE + an on-phone smdpStatus as "Onboard"; Triptel used to show
# it as "Not installed yet" because only esimStatus was read.

def _entry(iccid, esim_status, smdp_status, used=0):
    return {
        "iccid": iccid, "esimStatus": esim_status, "smdpStatus": smdp_status,
        "totalVolume": 1024 * 1024 * 1024, "orderUsage": used, "totalDuration": 7, "durationUnit": "DAY",
        "activateTime": "2026-11-13T06:00:00+00:00" if esim_status in ("IN_USE", "USED_UP", "USED_EXPIRED") else None,
        "expiredTime": "2026-11-20T06:00:00+00:00",
    }


@pytest.mark.parametrize("esim_status,smdp_status,installed,activated,label", [
    ("GOT_RESOURCE", "RELEASED", False, False, "Not installed yet"),
    ("GOT_RESOURCE", "DOWNLOAD", False, False, "Not installed yet"),
    ("GOT_RESOURCE", "INSTALLATION", True, False, "Onboard"),
    ("GOT_RESOURCE", "ENABLED", True, False, "Onboard"),
    ("GOT_RESOURCE", "DISABLED", True, False, "Onboard"),
    ("IN_USE", "ENABLED", True, True, "In use"),
    ("IN_USE", "DOWNLOAD", True, True, "In use"),
    ("IN_USE", "DISABLED", True, True, "In use"),
    ("USED_UP", "ENABLED", True, True, "Data used up"),
    ("USED_UP", "DISABLED", True, True, "Data used up"),
    ("USED_EXPIRED", "ENABLED", True, True, "Expired"),
    ("USED_EXPIRED", "DISABLED", True, True, "Expired"),
    ("CANCEL", "RELEASED", False, False, "Cancelled"),
    ("CANCEL", "DOWNLOAD", False, False, "Cancelled"),
    ("REVOKED", "DELETED", False, False, "Revoked"),
    ("REVOKED", "ENABLED", True, False, "Revoked"),
])
async def test_every_status_pair_seen_on_beta(client, db_session, esim_status, smdp_status, installed, activated, label):
    profile, order, product = await _esimaccess_profile(client, db_session)
    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim",
        AsyncMock(return_value={"esimList": [_entry(profile.iccid, esim_status, smdp_status)]}),
    ):
        row = await esim_telemetry_svc.get_telemetry(db_session, profile, product, order)

    assert row.status_text == esim_status
    assert row.smdp_status == smdp_status
    data = esim_telemetry_svc.serialize(row, profile, product, order)
    assert data["status"]["is_installed"] is installed
    assert data["status"]["is_activated"] is activated
    assert data["status"]["label"] == label
    assert data["status"]["supplier_status"] == esim_status
    assert data["status"]["supplier_smdp_status"] == smdp_status


async def test_onboard_is_installed_but_the_validity_clock_has_not_started(client, db_session):
    """Installed, no data used: the page must say it's on the phone, and must
    not start the validity window - eSIM Access's plan starts on first use."""
    profile, order, product = await _esimaccess_profile(client, db_session)
    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim",
        AsyncMock(return_value={"esimList": [_entry(profile.iccid, "GOT_RESOURCE", "ENABLED")]}),
    ):
        row = await esim_telemetry_svc.get_telemetry(db_session, profile, product, order)

    assert row.is_installed is True
    assert row.status_code == 0
    assert row.expires_at is None and row.activated_at is None
    await db_session.refresh(profile)
    assert profile.activated_at is None and profile.expires_at is None

    data = esim_telemetry_svc.serialize(row, profile, product, order)
    assert data["status"]["label"] == "Onboard"
    assert data["validity"]["expires_at"] is None
    assert data["validity"]["note"].startswith("Installed. Validity starts when it first connects")


async def test_a_used_up_esim_keeps_its_real_validity_window(client, db_session):
    """USED_UP used to count as "not installed", which hid the dates of an
    eSIM the customer had actually used."""
    profile, order, product = await _esimaccess_profile(client, db_session)
    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim",
        AsyncMock(return_value={"esimList": [_entry(profile.iccid, "USED_UP", "ENABLED", used=1024 * 1024 * 1024)]}),
    ):
        row = await esim_telemetry_svc.get_telemetry(db_session, profile, product, order)

    await db_session.refresh(profile)
    assert profile.activated_at == datetime(2026, 11, 13, 6, 0, tzinfo=timezone.utc)
    assert profile.expires_at == datetime(2026, 11, 20, 6, 0, tzinfo=timezone.utc)
    data = esim_telemetry_svc.serialize(row, profile, product, order)
    assert data["status"]["label"] == "Data used up"
    assert Decimal(data["usage"]["remaining_mb"]) == 0


# --- eSIM Access status persisted on the profile ------------------------
# An eSIM cancelled/revoked/suspended/expired in the eSIM Access console
# used to change only the telemetry row, so My eSIMs kept saying RELEASED.

from app.models.order import ESIMStatus  # noqa: E402


async def _sync(db_session, profile, order, product, esim_status, smdp_status="ENABLED"):
    # Each call stands for a separate, later refresh: clear the forced-
    # refresh cooldown so it really re-fetches.
    from sqlalchemy import update
    from app.models.esim_telemetry import ESIMTelemetry
    await db_session.execute(update(ESIMTelemetry).where(ESIMTelemetry.esim_profile_id == profile.id)
                             .values(last_forced_at=None))
    await db_session.commit()
    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim",
        AsyncMock(return_value={"esimList": [_entry(profile.iccid, esim_status, smdp_status)]}),
    ):
        await esim_telemetry_svc.get_telemetry(db_session, profile, product, order, force=True)
    await db_session.refresh(profile)


async def _released(client, db_session, status=ESIMStatus.RELEASED):
    profile, order, product = await _esimaccess_profile(client, db_session)
    profile.status = status
    await db_session.commit()
    return profile, order, product


@pytest.mark.parametrize("esim_status,expected", [
    ("CANCEL", ESIMStatus.CANCELLED),
    ("REVOKED", ESIMStatus.REVOKED),
    ("SUSPENDED", ESIMStatus.SUSPENDED),
    ("USED_EXPIRED", ESIMStatus.EXPIRED),
    ("UNUSED_EXPIRED", ESIMStatus.EXPIRED),
])
async def test_supplier_status_is_persisted_on_the_profile(client, db_session, esim_status, expected):
    profile, order, product = await _released(client, db_session)
    await _sync(db_session, profile, order, product, esim_status, "RELEASED")
    assert profile.status == expected


async def test_my_esims_shows_a_console_cancel(client, db_session):
    profile, order, product = await _released(client, db_session)
    owner = await register_and_login(client, "consolecancel")
    order.buyer_id = owner["user_id"]
    profile.beneficiary_id = owner["user_id"]
    await db_session.commit()

    await _sync(db_session, profile, order, product, "CANCEL", "RELEASED")

    mine = (await client.get("/api/v1/orders/my-esims", headers=owner["headers"])).json()
    assert [m["status"] for m in mine if m["id"] == profile.id] == ["CANCELLED"]


@pytest.mark.parametrize("before,back_with", [
    (ESIMStatus.ACTIVE, "IN_USE"),
    (ESIMStatus.RELEASED, "GOT_RESOURCE"),
    (ESIMStatus.RELEASED, "IN_USE"),  # restores what it was, not the new state's meaning
])
async def test_unsuspend_restores_the_prior_status(client, db_session, before, back_with):
    profile, order, product = await _released(client, db_session, status=before)
    await _sync(db_session, profile, order, product, "SUSPENDED")
    assert profile.status == ESIMStatus.SUSPENDED
    assert profile.status_before_suspend == before

    await _sync(db_session, profile, order, product, back_with)
    assert profile.status == before
    assert profile.status_before_suspend is None


@pytest.mark.parametrize("back_with,expected", [("IN_USE", ESIMStatus.ACTIVE), ("GOT_RESOURCE", ESIMStatus.RELEASED)])
async def test_a_suspend_with_no_saved_prior_falls_back_to_the_new_state(client, db_session, back_with, expected):
    """Suspended before status_before_suspend existed (or set by hand)."""
    profile, order, product = await _released(client, db_session, status=ESIMStatus.SUSPENDED)
    assert profile.status_before_suspend is None
    await _sync(db_session, profile, order, product, back_with)
    assert profile.status == expected


@pytest.mark.parametrize("final", [ESIMStatus.CANCELLED, ESIMStatus.REVOKED, ESIMStatus.EXPIRED])
async def test_a_final_status_is_never_brought_back(client, db_session, final):
    profile, order, product = await _released(client, db_session, status=final)
    await _sync(db_session, profile, order, product, "IN_USE")
    assert profile.status == final


@pytest.mark.parametrize("esim_status", ["USED_UP", "GOT_RESOURCE", "IN_USE", "SOMETHING_NEW"])
async def test_other_statuses_leave_a_live_profile_alone(client, db_session, esim_status):
    profile, order, product = await _released(client, db_session)
    await _sync(db_session, profile, order, product, esim_status)
    assert profile.status == ESIMStatus.RELEASED


async def test_a_supplier_failure_leaves_the_status_alone(client, db_session):
    profile, order, product = await _released(client, db_session)
    with patch.object(esim_telemetry_svc.ESIMAccessAdapter, "query_esim",
                      AsyncMock(side_effect=ESIMAccessError("timeout"))):
        await esim_telemetry_svc.get_telemetry(db_session, profile, product, order, force=True)
    await db_session.refresh(profile)
    assert profile.status == ESIMStatus.RELEASED


async def test_the_esim_status_webhook_persists_a_console_cancel(client, db_session):
    """The real trigger: eSIM Access posts ESIM_STATUS after a console cancel;
    the status still comes from the re-fetch, never the payload."""
    profile, order, product = await _released(client, db_session)
    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim",
        AsyncMock(return_value={"esimList": [_entry(profile.iccid, "CANCEL", "RELEASED")]}),
    ):
        res = await client.post(
            "/api/v1/webhooks/esimaccess",
            json={"notifyType": "ESIM_STATUS", "content": {"iccid": profile.iccid, "esimStatus": "CANCEL"}},
        )
    assert res.status_code == 200, res.text
    await db_session.refresh(profile)
    assert profile.status == ESIMStatus.CANCELLED


# --- refund on cancel: only if the eSIM never reached a phone ------------
# Owner's rule (2026-12-08). A cancel refunds eSIM Access's wholesale cost
# to OUR balance; this is the customer's own refund.

from sqlalchemy import select as _select  # noqa: E402

from app.models.audit import AuditLog  # noqa: E402
from app.models.order import OrderStatus  # noqa: E402
from app.models.wallet import LedgerRefType, Wallet, WalletLedgerEntry, WalletType  # noqa: E402
from app.services.ledger_svc import LedgerService  # noqa: E402


async def _balance(db_session, user_id):
    w = (await db_session.execute(_select(Wallet).where(
        Wallet.user_id == user_id, Wallet.wallet_type == WalletType.DEFAULT))).scalar_one()
    await db_session.refresh(w)
    return Decimal(str(w.balance))


async def _refunds(db_session, order_id):
    return (await db_session.execute(_select(WalletLedgerEntry).where(
        WalletLedgerEntry.reference_id == order_id, WalletLedgerEntry.reference_type == LedgerRefType.REFUND,
    ))).scalars().all()


@pytest.mark.parametrize("smdp_at_cancel", ["RELEASED", "DOWNLOAD"])  # both seen on beta for CANCEL
async def test_a_never_installed_cancel_refunds_the_customer_once(client, db_session, smdp_at_cancel):
    profile, order, product = await _released(client, db_session)
    before = await _balance(db_session, order.buyer_id)

    await _sync(db_session, profile, order, product, "CANCEL", smdp_at_cancel)
    await db_session.refresh(order)
    assert profile.status == ESIMStatus.CANCELLED
    assert order.status == OrderStatus.CANCELLED
    assert await _balance(db_session, order.buyer_id) == before + Decimal("4.00")

    # eSIM Access repeats itself (webhook retry, later refresh): no second refund.
    await _sync(db_session, profile, order, product, "CANCEL", smdp_at_cancel)
    assert await _balance(db_session, order.buyer_id) == before + Decimal("4.00")
    assert len(await _refunds(db_session, order.id)) == 1


@pytest.mark.parametrize("first_seen", [("GOT_RESOURCE", "ENABLED"), ("GOT_RESOURCE", "INSTALLATION"), ("IN_USE", "ENABLED")])
async def test_a_cancel_after_it_was_on_a_phone_is_not_refunded(client, db_session, first_seen):
    profile, order, product = await _released(client, db_session)
    await _sync(db_session, profile, order, product, *first_seen)
    before = await _balance(db_session, order.buyer_id)

    await _sync(db_session, profile, order, product, "CANCEL", "RELEASED")
    await db_session.refresh(order)
    assert profile.status == ESIMStatus.CANCELLED
    assert order.status == OrderStatus.COMPLETED
    assert await _balance(db_session, order.buyer_id) == before
    assert await _refunds(db_session, order.id) == []


async def test_a_cancel_of_an_esim_deleted_from_a_phone_is_not_refunded(client, db_session):
    profile, order, product = await _released(client, db_session)
    await _sync(db_session, profile, order, product, "CANCEL", "DELETED")
    assert await _refunds(db_session, order.id) == []


async def test_a_cancel_of_an_activated_esim_is_not_refunded(client, db_session):
    profile, order, product = await _released(client, db_session)
    profile.activated_at = datetime(2026, 11, 13, tzinfo=timezone.utc)
    await db_session.commit()
    await _sync(db_session, profile, order, product, "CANCEL", "RELEASED")
    assert await _refunds(db_session, order.id) == []


async def test_an_order_that_is_not_completed_is_not_refunded_again(client, db_session):
    profile, order, product = await _released(client, db_session)
    order.status = OrderStatus.FAILED  # already refunded by the provisioning path
    await db_session.commit()
    await _sync(db_session, profile, order, product, "CANCEL", "RELEASED")
    assert await _refunds(db_session, order.id) == []


async def test_other_final_statuses_never_refund(client, db_session):
    for status in ("REVOKED", "USED_EXPIRED", "UNUSED_EXPIRED", "SUSPENDED"):
        profile, order, product = await _released(client, db_session)
        await _sync(db_session, profile, order, product, status, "RELEASED")
        assert await _refunds(db_session, order.id) == [], status


async def test_a_paid_commission_is_flagged_not_reversed(client, db_session):
    profile, order, product = await _released(client, db_session)
    merchant = await register_and_login(client, "cancelcommission")
    commission_wallet = await LedgerService.ensure_commission_wallet(db_session, merchant["user_id"])
    await LedgerService.credit(db_session, commission_wallet.id, Decimal("0.40"), LedgerRefType.COMMISSION_EARNED,
                               ref_id=order.id, description="test commission", idempotency_key=f"tc-{order.id}")
    await db_session.commit()

    await _sync(db_session, profile, order, product, "CANCEL", "RELEASED")
    assert len(await _refunds(db_session, order.id)) == 1
    audit = (await db_session.execute(_select(AuditLog).where(AuditLog.action == "ESIM_CANCELLED_REFUNDED")
                                      .order_by(AuditLog.created_at.desc()))).scalars().first()
    assert audit.after_state["order_id"] == order.id
    assert audit.after_state["commission_entries_not_reversed"] == 1
    assert audit.after_state["source"] == "esimaccess_status"


async def test_the_webhook_refunds_a_never_installed_console_cancel(client, db_session):
    profile, order, product = await _released(client, db_session)
    before = await _balance(db_session, order.buyer_id)
    with patch.object(
        esim_telemetry_svc.ESIMAccessAdapter, "query_esim",
        AsyncMock(return_value={"esimList": [_entry(profile.iccid, "CANCEL", "DOWNLOAD")]}),
    ):
        res = await client.post(
            "/api/v1/webhooks/esimaccess",
            json={"notifyType": "ESIM_STATUS", "content": {"iccid": profile.iccid, "esimStatus": "CANCEL"}},
        )
    assert res.status_code == 200, res.text
    assert await _balance(db_session, order.buyer_id) == before + Decimal("4.00")


async def test_an_already_cancelled_profile_is_still_refunded_on_the_next_cancel(client, db_session):
    """Real case on beta: 6 profiles became CANCELLED by the status sync
    before refunds existed. The next CANCEL answer must refund them once."""
    profile, order, product = await _released(client, db_session, status=ESIMStatus.CANCELLED)
    before = await _balance(db_session, order.buyer_id)

    await _sync(db_session, profile, order, product, "CANCEL", "DOWNLOAD")
    await db_session.refresh(order)
    assert order.status == OrderStatus.CANCELLED
    assert await _balance(db_session, order.buyer_id) == before + Decimal("4.00")

    await _sync(db_session, profile, order, product, "CANCEL", "DOWNLOAD")
    assert len(await _refunds(db_session, order.id)) == 1
