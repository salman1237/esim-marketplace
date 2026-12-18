"""FR-A01: ordering the Triptel eSIM adapter (from the Flutter app's FR-G07
and the website's /adapter page).

The user's flow (2026-12-18): a phone without eSIM is offered the adapter;
"when someone orders an adapter we will get new order in (website, email)".
So an order must be stored, show up for staff, and email the team. There is
no price or payment: staff confirm those with the customer.
"""
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.api.v1 import adapter_orders as adapter_api
from app.models.adapter_order import AdapterOrder
from conftest import register_and_login

pytestmark = pytest.mark.asyncio

BODY = {
    "full_name": "Rahim Uddin",
    "phone": "+8801712345678",
    "email": "rahim@example.test",
    "address": "House 12, Road 5, Dhanmondi, Dhaka",
    "quantity": 2,
    "note": "Call after 5 pm",
    "source": "APP",
}


@pytest.fixture(autouse=True)
def _fresh_rate_limit():
    adapter_api._recent.clear()
    yield
    adapter_api._recent.clear()


async def test_guest_order_is_stored_and_the_team_is_emailed(client, db_session):
    with patch.object(adapter_api.notify_svc, "notify_background") as notify:
        res = await client.post("/api/v1/adapter-orders", json=BODY)
    assert res.status_code == 201, res.text
    data = res.json()
    assert data["order_no"].startswith("ADP-")
    assert data["status"] == "NEW"
    assert data["user_id"] is None
    assert data["quantity"] == 2 and data["source"] == "APP"

    row = (await db_session.execute(
        select(AdapterOrder).where(AdapterOrder.order_no == data["order_no"]))).scalar_one()
    assert row.phone == "+8801712345678"

    notify.assert_called_once()
    kwargs = notify.call_args.kwargs
    # A guest's typed-in address is never emailed (public endpoint); the
    # team copy (copy_system defaults on) carries every detail.
    assert kwargs["to"] is None
    assert kwargs.get("copy_system", True) is True
    rows = dict(kwargs["rows"])
    assert rows["Phone"] == "+8801712345678"
    assert rows["Delivery address"] == BODY["address"]
    assert rows["Quantity"] == "2"
    assert rows["Ordered from"] == "Triptel app"
    assert data["order_no"] in kwargs["subject"]


async def test_signed_in_order_links_the_account_and_confirms_by_email(client):
    user = await register_and_login(client)
    body = {**BODY, "email": None, "source": "WEB"}
    with patch.object(adapter_api.notify_svc, "notify_background") as notify:
        res = await client.post("/api/v1/adapter-orders", json=body, headers=user["headers"])
    assert res.status_code == 201, res.text
    data = res.json()
    assert data["user_id"] == user["user_id"]
    assert data["email"] == user["email"]  # falls back to the account's
    assert notify.call_args.kwargs["to"] == user["email"]
    assert dict(notify.call_args.kwargs["rows"])["Ordered from"] == "Website"


async def test_a_bad_token_is_just_a_guest_order(client):
    with patch.object(adapter_api.notify_svc, "notify_background"):
        res = await client.post("/api/v1/adapter-orders", json=BODY,
                                headers={"Authorization": "Bearer not-a-token"})
    assert res.status_code == 201, res.text
    assert res.json()["user_id"] is None


@pytest.mark.parametrize("patch_body", [
    {"full_name": ""}, {"phone": "abc"}, {"address": "short"}, {"quantity": 0},
    {"quantity": 11}, {"email": "not-an-email"}, {"source": "ADMIN"},
])
async def test_invalid_orders_are_rejected(client, patch_body):
    with patch.object(adapter_api.notify_svc, "notify_background") as notify:
        res = await client.post("/api/v1/adapter-orders", json={**BODY, **patch_body})
    assert res.status_code == 422, res.text
    notify.assert_not_called()


async def test_rate_limited_per_client(client):
    with patch.object(adapter_api.notify_svc, "notify_background"):
        for _ in range(adapter_api.RATE_LIMIT):
            assert (await client.post("/api/v1/adapter-orders", json=BODY)).status_code == 201
        res = await client.post("/api/v1/adapter-orders", json=BODY)
    assert res.status_code == 429


async def test_staff_list_and_update_orders(client, promote_role):
    admin = await register_and_login(client, "admin")
    await promote_role(admin["user_id"], "ADMIN")
    with patch.object(adapter_api.notify_svc, "notify_background"):
        created = (await client.post("/api/v1/adapter-orders", json=BODY)).json()

    res = await client.get("/api/v1/admin/adapter-orders", headers=admin["headers"])
    assert res.status_code == 200, res.text
    listing = res.json()
    assert created["order_no"] in [o["order_no"] for o in listing["orders"]]
    assert listing["new_count"] >= 1
    assert "SHIPPED" in listing["statuses"]

    res = await client.patch(f"/api/v1/admin/adapter-orders/{created['id']}",
                             json={"status": "CONFIRMED", "staff_note": "BDT 1500, COD"},
                             headers=admin["headers"])
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "CONFIRMED"
    assert res.json()["staff_note"] == "BDT 1500, COD"

    res = await client.patch(f"/api/v1/admin/adapter-orders/{created['id']}",
                             json={"status": "LOST"}, headers=admin["headers"])
    assert res.status_code == 422

    res = await client.get("/api/v1/admin/adapter-orders?status=CONFIRMED", headers=admin["headers"])
    assert [o["status"] for o in res.json()["orders"]] == ["CONFIRMED"] * len(res.json()["orders"])


async def test_customers_cannot_see_the_staff_list(client):
    user = await register_and_login(client)
    res = await client.get("/api/v1/admin/adapter-orders", headers=user["headers"])
    assert res.status_code == 403
    res = await client.patch("/api/v1/admin/adapter-orders/x", json={"status": "NEW"},
                             headers=user["headers"])
    assert res.status_code == 403


async def test_the_notice_wording(monkeypatch):
    """The notice helper itself: guest -> team only; the team intro asks
    staff to call the customer."""
    calls = []
    monkeypatch.setattr(adapter_api.notify_svc, "notify_background", lambda **kw: calls.append(kw))
    adapter_api.notify_svc.adapter_ordered(
        order_no="ADP-ABC123", full_name="Rahim", phone="+880171", email=None,
        address="Dhaka", quantity=1, note=None, source="WEB", customer_email=None,
    )
    assert calls[0]["to"] is None
    assert "Contact them" in calls[0]["system_intro"]
    assert calls[0]["highlight"] == "ADP-ABC123"
