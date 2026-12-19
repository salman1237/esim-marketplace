"""FR-N01..N03: push notifications to the mobile app.

The user's ask (2026-12-19): "push Notifications (in app specially package
related notifications before deadline or package lower data balance) and
cloud firebase notification maintain from the web Admin panel".

FCM itself is never called: `_post_message` (one HTTP POST per token) and
the access-token mint are patched, so these tests pin what is sent to whom,
what is stored, and that each package alert fires once.
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.models.esim_telemetry import ESIMTelemetry
from app.models.order import ESIMProfile, ESIMStatus, Order, OrderStatus, PaymentMethod
from app.models.push import PushDevice, PushNotification
from app.services import push_svc
from conftest import create_test_product, register_and_login

pytestmark = pytest.mark.asyncio

SA = {"project_id": "triptel-test", "client_email": "push@triptel-test.iam.gserviceaccount.com", "private_key": "k"}
TOKEN_A = "fcm-token-aaaaaaaaaaaaaaaaaaaaaaaa"
TOKEN_B = "fcm-token-bbbbbbbbbbbbbbbbbbbbbbbb"


def _fcm(result="ok"):
    """Patches Firebase as configured, with every send returning `result`."""
    post = AsyncMock(return_value=result)
    return (
        patch.object(push_svc, "service_account", return_value=SA),
        patch.object(push_svc, "_access_token", AsyncMock(return_value="access")),
        patch.object(push_svc, "_post_message", post),
        post,
    )


async def _admin(client, promote_role):
    admin = await register_and_login(client, "pushadmin")
    await promote_role(admin["user_id"], "ADMIN")
    return admin


def _sent_tokens(post: AsyncMock) -> list[str]:
    return [c.args[3]["message"]["token"] for c in post.call_args_list]


# --- devices ----------------------------------------------------------------

async def test_device_registration_is_an_upsert_owned_by_the_last_user(client, db_session):
    alice = await register_and_login(client, "pushalice")
    bob = await register_and_login(client, "pushbob")

    res = await client.post("/api/v1/notifications/devices", json={"token": TOKEN_A}, headers=alice["headers"])
    assert res.status_code == 204, res.text
    # Same phone, now signed in as Bob: the token moves, it isn't duplicated.
    res = await client.post("/api/v1/notifications/devices",
                            json={"token": TOKEN_A, "app_version": "1.0.1"}, headers=bob["headers"])
    assert res.status_code == 204, res.text

    rows = (await db_session.execute(select(PushDevice).where(PushDevice.token == TOKEN_A))).scalars().all()
    assert len(rows) == 1
    assert rows[0].user_id == bob["user_id"]
    assert rows[0].app_version == "1.0.1"


async def test_device_endpoints_need_a_signed_in_customer(client):
    res = await client.post("/api/v1/notifications/devices", json={"token": TOKEN_A})
    assert res.status_code == 401


async def test_unregister_only_removes_your_own_token(client, db_session):
    alice = await register_and_login(client, "pushunreg1")
    bob = await register_and_login(client, "pushunreg2")
    await client.post("/api/v1/notifications/devices", json={"token": TOKEN_A}, headers=alice["headers"])

    res = await client.delete(f"/api/v1/notifications/devices/{TOKEN_A}", headers=bob["headers"])
    assert res.status_code == 204
    assert (await db_session.execute(select(PushDevice).where(PushDevice.token == TOKEN_A))).scalar_one_or_none()

    res = await client.delete(f"/api/v1/notifications/devices/{TOKEN_A}", headers=alice["headers"])
    assert res.status_code == 204
    db_session.expire_all()
    assert (await db_session.execute(select(PushDevice).where(PushDevice.token == TOKEN_A))).scalar_one_or_none() is None


# --- admin send + inbox ---------------------------------------------------

async def test_admin_sends_to_one_customer_by_email(client, db_session, promote_role):
    admin = await _admin(client, promote_role)
    alice = await register_and_login(client, "pushtarget")
    bob = await register_and_login(client, "pushbystander")
    await client.post("/api/v1/notifications/devices", json={"token": TOKEN_A}, headers=alice["headers"])
    await client.post("/api/v1/notifications/devices", json={"token": TOKEN_B}, headers=bob["headers"])
    me = (await client.get("/api/v1/auth/me", headers=alice["headers"])).json()

    p1, p2, p3, post = _fcm()
    with p1, p2, p3:
        res = await client.post("/api/v1/admin/push-notifications", headers=admin["headers"], json={
            "title": "Your refund is done", "body": "We refunded your order.",
            "target": "USER", "user_email": me["email"].upper(),
        })
    assert res.status_code == 201, res.text
    assert res.json()["sent_count"] == 1
    assert _sent_tokens(post) == [TOKEN_A]

    # Alice's inbox has it; Bob's doesn't.
    inbox = (await client.get("/api/v1/notifications", headers=alice["headers"])).json()
    assert [n["title"] for n in inbox] == ["Your refund is done"]
    assert (await client.get("/api/v1/notifications", headers=bob["headers"])).json() == []


async def test_admin_broadcast_reaches_every_device_and_every_inbox(client, db_session, promote_role):
    admin = await _admin(client, promote_role)
    alice = await register_and_login(client, "pushall1")
    bob = await register_and_login(client, "pushall2")
    await client.post("/api/v1/notifications/devices", json={"token": TOKEN_A}, headers=alice["headers"])
    await client.post("/api/v1/notifications/devices", json={"token": TOKEN_B}, headers=bob["headers"])

    p1, p2, p3, post = _fcm()
    with p1, p2, p3:
        res = await client.post("/api/v1/admin/push-notifications", headers=admin["headers"],
                                json={"title": "Eid offer", "body": "20 % off all plans", "target": "ALL"})
    assert res.status_code == 201, res.text
    assert set(_sent_tokens(post)) >= {TOKEN_A, TOKEN_B}
    for who in (alice, bob):
        inbox = (await client.get("/api/v1/notifications", headers=who["headers"])).json()
        assert inbox[0]["title"] == "Eid offer"

    listing = (await client.get("/api/v1/admin/push-notifications", headers=admin["headers"])).json()
    assert listing["items"][0]["title"] == "Eid offer"
    assert listing["items"][0]["user_email"] is None


async def test_a_broadcast_sent_before_signup_is_not_in_a_new_inbox(client, db_session):
    db_session.add(PushNotification(title="Old news", body="x", kind="ADMIN",
                                    created_at=datetime.now(timezone.utc) - timedelta(days=30)))
    await db_session.commit()
    newcomer = await register_and_login(client, "pushnewcomer")
    assert (await client.get("/api/v1/notifications", headers=newcomer["headers"])).json() == []


async def test_admin_push_endpoints_are_admin_only(client):
    user = await register_and_login(client, "pushnotadmin")
    assert (await client.get("/api/v1/admin/push-notifications", headers=user["headers"])).status_code == 403
    res = await client.post("/api/v1/admin/push-notifications", headers=user["headers"],
                            json={"title": "x", "body": "y", "target": "ALL"})
    assert res.status_code == 403


async def test_unknown_email_is_a_clear_404(client, promote_role):
    admin = await _admin(client, promote_role)
    res = await client.post("/api/v1/admin/push-notifications", headers=admin["headers"], json={
        "title": "x", "body": "y", "target": "USER", "user_email": "nobody@example.com"})
    assert res.status_code == 404


async def test_without_firebase_it_still_lands_in_the_inbox(client, db_session, promote_role):
    admin = await _admin(client, promote_role)
    alice = await register_and_login(client, "pushnofirebase")
    await client.post("/api/v1/notifications/devices", json={"token": TOKEN_A}, headers=alice["headers"])
    with patch.object(push_svc, "service_account", return_value=None):
        res = await client.post("/api/v1/admin/push-notifications", headers=admin["headers"],
                                json={"title": "Hello", "body": "World", "target": "ALL"})
    assert res.status_code == 201, res.text
    assert res.json()["configured"] is False
    assert res.json()["sent_count"] == 0
    inbox = (await client.get("/api/v1/notifications", headers=alice["headers"])).json()
    assert inbox[0]["title"] == "Hello"


async def test_a_dead_token_is_deleted(client, db_session, promote_role):
    admin = await _admin(client, promote_role)
    alice = await register_and_login(client, "pushdead")
    await client.post("/api/v1/notifications/devices", json={"token": TOKEN_A}, headers=alice["headers"])
    p1, p2, p3, _post = _fcm("invalid")
    with p1, p2, p3:
        await client.post("/api/v1/admin/push-notifications", headers=admin["headers"],
                          json={"title": "x", "body": "y", "target": "ALL"})
    db_session.expire_all()
    assert (await db_session.execute(select(PushDevice).where(PushDevice.token == TOKEN_A))).scalar_one_or_none() is None


# --- FR-N03 package alerts: thresholds (pure) ------------------------------

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def _snap(*, activated=True, expires_in=None, allowance=None, remaining=None, days=None, activated_ago=None):
    return {
        "product": {"title": "Thailand 3 GB"},
        "status": {"is_activated": activated},
        "validity": {
            "days": days,
            "expires_at": NOW + expires_in if expires_in is not None else None,
            "activated_at": NOW - activated_ago if activated_ago is not None else None,
        },
        "usage": {"allowance_mb": allowance, "remaining_mb": remaining},
    }


def _keys(alerts):
    return [a[0].split(":")[0] for a in alerts]


async def test_no_alerts_before_the_plan_is_activated():
    assert push_svc.alerts_for(_snap(activated=False, expires_in=timedelta(hours=5),
                                     allowance="1024", remaining="10"), NOW) == []


async def test_expiry_warns_at_three_days_then_one_day_never_both():
    assert _keys(push_svc.alerts_for(_snap(expires_in=timedelta(days=2, hours=12)), NOW)) == ["expiry3d"]
    assert _keys(push_svc.alerts_for(_snap(expires_in=timedelta(hours=20)), NOW)) == ["expiry1d"]
    assert push_svc.alerts_for(_snap(expires_in=timedelta(days=5)), NOW) == []
    assert "less than an hour" in push_svc.alerts_for(_snap(expires_in=timedelta(minutes=20)), NOW)[0][3]


async def test_low_data_warns_at_twenty_percent_left():
    alerts = push_svc.alerts_for(_snap(allowance="3072", remaining="400"), NOW)
    assert _keys(alerts) == ["lowdata20"]
    assert "400 MB left" in alerts[0][3]
    assert push_svc.alerts_for(_snap(allowance="3072", remaining="2000"), NOW) == []
    # Unlimited (no allowance) and fully used up (nothing left to save) don't nag.
    assert push_svc.alerts_for(_snap(allowance=None, remaining=None), NOW) == []
    assert push_svc.alerts_for(_snap(allowance="3072", remaining="0"), NOW) == []


async def test_a_finished_plan_gets_no_alert_at_all():
    # Review B1: VivaPe eSIMs stay ACTIVE after the plan ends; a past
    # customer with 10 % left must not be told to "top up now".
    assert push_svc.alerts_for(_snap(expires_in=-timedelta(days=3), allowance="3072", remaining="300"), NOW) == []
    # End date unknown, but activated 20 days ago on a 15-day plan.
    assert push_svc.alerts_for(_snap(days=15, activated_ago=timedelta(days=20),
                                     allowance="3072", remaining="300"), NOW) == []
    # Same plan still running (activated 5 days ago): low data is due.
    assert _keys(push_svc.alerts_for(_snap(days=15, activated_ago=timedelta(days=5),
                                           allowance="3072", remaining="300"), NOW)) == ["lowdata20"]


async def test_short_plans_are_not_warned_the_moment_they_start():
    # Review B4: a 1-day pass has "<= 3 days left" from the first minute.
    assert push_svc.alerts_for(_snap(days=1, expires_in=timedelta(hours=20)), NOW) == []
    assert push_svc.alerts_for(_snap(days=3, expires_in=timedelta(days=2, hours=20)), NOW) == []
    # A 3-day plan still gets the 1-day warning.
    assert _keys(push_svc.alerts_for(_snap(days=3, expires_in=timedelta(hours=20)), NOW)) == ["expiry1d"]


async def test_a_top_up_starts_a_new_alert_cycle():
    # Review B3: the dedupe suffix carries the cycle, so after a top-up
    # (new end date / bigger allowance) the customer can be warned again.
    before = push_svc.alerts_for(_snap(expires_in=timedelta(hours=20), allowance="1024", remaining="100"), NOW)
    after = push_svc.alerts_for(_snap(expires_in=timedelta(days=7, hours=20), allowance="4096", remaining="300"),
                                NOW + timedelta(days=7))
    assert {a[0] for a in before}.isdisjoint({a[0] for a in after})
    assert _keys(after) == ["expiry1d", "lowdata20"]


# --- FR-N03 package alerts: the job ----------------------------------------

async def _active_esim(client, db_session, *, expires_in, used_mb, total_mb=1024):
    user = await register_and_login(client, f"pushesim{uuid.uuid4().hex[:4]}")
    product = await create_test_product(db_session)
    suffix = uuid.uuid4().hex[:6]
    order = Order(order_no=f"PSH-{suffix}", buyer_id=user["user_id"], beneficiary_id=user["user_id"],
                  product_id=product.id, total_amount=product.retail_price,
                  payment_method=PaymentMethod.WALLET, status=OrderStatus.COMPLETED)
    db_session.add(order)
    await db_session.flush()
    now = datetime.now(timezone.utc)
    profile = ESIMProfile(order_id=order.id, beneficiary_id=user["user_id"], iccid=f"891{uuid.uuid4().hex[:15]}",
                          status=ESIMStatus.ACTIVE, activated_at=now - timedelta(days=5), expires_at=now + expires_in)
    db_session.add(profile)
    await db_session.flush()
    # Fresh snapshot, so get_telemetry serves it from cache (no supplier call).
    db_session.add(ESIMTelemetry(esim_profile_id=profile.id, is_installed=True, status_code=1,
                                 data_used_mb=Decimal(used_mb), data_used_bytes=int(used_mb) * 1024 * 1024,
                                 total_volume_bytes=total_mb * 1024 * 1024, fetched_at=now))
    await db_session.commit()
    await client.post("/api/v1/notifications/devices", json={"token": TOKEN_A}, headers=user["headers"])
    return user, profile


async def test_package_alerts_job_sends_each_alert_once(client, db_session):
    user, profile = await _active_esim(client, db_session, expires_in=timedelta(hours=20), used_mb=900)
    esim_id = profile.id

    p1, p2, p3, post = _fcm()
    with p1, p2, p3:
        first = await push_svc.send_package_alerts(db_session)
        second = await push_svc.send_package_alerts(db_session)

    assert first["alerts"] == 2
    assert second["alerts"] == 0
    assert _sent_tokens(post) == [TOKEN_A, TOKEN_A]
    payload = post.call_args_list[0].args[3]["message"]
    assert payload["data"] == {"type": "esim", "esim_id": esim_id}

    inbox = (await client.get("/api/v1/notifications", headers=user["headers"])).json()
    assert sorted(n["kind"] for n in inbox) == ["EXPIRY", "LOW_DATA"]


async def test_package_alerts_job_skips_a_finished_plan(client, db_session):
    # An ACTIVE eSIM whose plan ended 5 days ago with 10 % left. (Not
    # "yesterday": this suite's DB isn't rolled back per test, and a trip
    # that ended in the last 36 h is a candidate in test_trip_feedback.)
    await _active_esim(client, db_session, expires_in=-timedelta(days=5), used_mb=920)
    p1, p2, p3, post = _fcm()
    with p1, p2, p3:
        result = await push_svc.send_package_alerts(db_session)
    assert result["alerts"] == 0
    post.assert_not_called()


async def test_package_alerts_job_ignores_a_healthy_plan(client, db_session):
    await _active_esim(client, db_session, expires_in=timedelta(days=10), used_mb=100)
    p1, p2, p3, post = _fcm()
    with p1, p2, p3:
        result = await push_svc.send_package_alerts(db_session)
    assert result["alerts"] == 0
    post.assert_not_called()
