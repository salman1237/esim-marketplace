"""FR-P01: a Partner API order for a named customer.

Before this, every Partner API order went on an invented placeholder
account (user_<random>@customer.esim.local), which is what showed in the
admin order list. Now a partner can send `customer` {email, name, phone}:
an existing Triptel account with that email gets the eSIM, otherwise one is
created for them - the same rule as "buy for a customer" on the website.
"""
import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.core.database import AsyncSessionLocal
from app.models.order import Order
from app.models.push import PushNotification
from app.models.user import User
from app.services.email_svc import EmailService
from conftest import create_test_product, fund_wallet, register_and_login
from test_partner_orders import _make_partner

pytestmark = pytest.mark.asyncio


@pytest.fixture
def account_emails(monkeypatch):
    """SMTP is not configured in tests, so capture the call instead."""
    sent = []

    async def _capture(db, to_email, **kwargs):
        sent.append({"to": to_email, **kwargs})
        return True

    monkeypatch.setattr(EmailService, "send_account_created", classmethod(
        lambda cls, db, to_email, **kw: _capture(db, to_email, **kw)
    ))
    return sent


async def _funded_partner(client, db_session, promote_role):
    suffix = uuid.uuid4().hex[:6]
    headers, user_id, _ = await _make_partner(client, db_session, promote_role, suffix)
    await fund_wallet(db_session, user_id, Decimal("100.0000"))
    product = await create_test_product(db_session, price=Decimal("10.0000"))
    return headers, user_id, product


def _email(tag: str) -> str:
    return f"{tag}_{uuid.uuid4().hex[:8]}@example.com"


async def _user_by_email(email: str) -> User | None:
    async with AsyncSessionLocal() as s:
        return (await s.execute(select(User).where(func.lower(User.email) == email.lower()))).scalar_one_or_none()


async def _order(order_id: str) -> Order:
    async with AsyncSessionLocal() as s:
        return (await s.execute(select(Order).where(Order.id == order_id))).scalar_one()


async def _pushes(user_id: str, wait: float = 3.0) -> list[str]:
    """The push is sent from a task started after the provisioning commit."""
    deadline = asyncio.get_running_loop().time() + wait
    while True:
        async with AsyncSessionLocal() as s:
            kinds = list((await s.execute(
                select(PushNotification.kind).where(PushNotification.user_id == user_id)
            )).scalars().all())
        if kinds or asyncio.get_running_loop().time() > deadline:
            return [str(getattr(k, "value", k)) for k in kinds]
        await asyncio.sleep(0.1)


async def test_a_new_customer_gets_an_account_with_their_details(client, db_session, promote_role, account_emails):
    headers, _, product = await _funded_partner(client, db_session, promote_role)
    email = _email("newcust")

    res = await client.post("/api/v1/partner/orders", json={
        "product_id": product.id, "customer_reference": "c-1",
        "customer": {"email": email, "name": "Imran Bipu", "phone": "+880 1711-223355"},
    }, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["customer_email"] == email

    user = await _user_by_email(email)
    assert user is not None, "no account was created for the customer"
    assert user.full_name == "Imran Bipu"
    assert user.phone == "+880 1711-223355"
    assert user.role.value == "USER"
    assert user.must_change_password is True
    assert (await _order(res.json()["order_id"])).beneficiary_id == user.id

    await asyncio.sleep(0.3)
    assert [m["to"] for m in account_emails] == [email]
    assert account_emails[0]["for_order"] == res.json()["order_no"]
    assert account_emails[0]["created_by"].startswith("Order Partner"), "the email must name the partner"


async def test_the_new_customer_can_sign_in_and_see_the_esim(client, db_session, promote_role, account_emails):
    headers, _, product = await _funded_partner(client, db_session, promote_role)
    email = _email("signin")
    res = await client.post("/api/v1/partner/orders", json={
        "product_id": product.id, "customer": {"email": email, "phone": "01711-223355"},
    }, headers=headers)
    assert res.status_code == 200, res.text
    await asyncio.sleep(0.3)

    login = await client.post("/api/v1/auth/login", json={"email": email, "password": "01711223355"})
    assert login.status_code == 200, login.text
    mine = await client.get("/api/v1/orders/my-esims",
                            headers={"Authorization": f"Bearer {login.json()['access_token']}"})
    assert mine.status_code == 200, mine.text
    assert len(mine.json()) == 1, "the eSIM the partner bought is not on the customer's account"


async def test_an_existing_customer_gets_it_on_their_own_account(client, db_session, promote_role, account_emails):
    customer = await register_and_login(client, "partnerrepeat")
    headers, _, product = await _funded_partner(client, db_session, promote_role)
    async with AsyncSessionLocal() as s:
        before = (await s.execute(select(func.count()).select_from(User))).scalar_one()

    res = await client.post("/api/v1/partner/orders", json={
        "product_id": product.id,
        "customer": {"email": customer["email"].upper(), "name": "Someone Else", "phone": "01999999999"},
    }, headers=headers)
    assert res.status_code == 200, res.text

    assert (await _order(res.json()["order_id"])).beneficiary_id == customer["user_id"], "matched case-sensitively"
    async with AsyncSessionLocal() as s:
        after = (await s.execute(select(func.count()).select_from(User))).scalar_one()
    assert after == before, "a second account was made for an existing customer"

    user = await _user_by_email(customer["email"])
    assert user.full_name != "Someone Else", "a partner overwrote an existing customer's name"
    assert user.phone == "+8801700000000", "a partner overwrote an existing customer's phone"
    await asyncio.sleep(0.3)
    assert account_emails == [], "sign-in details were emailed for an account that already existed"


async def test_the_partner_can_keep_the_account_email_to_itself(client, db_session, promote_role, account_emails):
    headers, _, product = await _funded_partner(client, db_session, promote_role)
    email = _email("quiet")
    res = await client.post("/api/v1/partner/orders", json={
        "product_id": product.id, "customer": {"email": email, "send_account_email": False},
    }, headers=headers)
    assert res.status_code == 200, res.text
    await asyncio.sleep(0.3)
    assert await _user_by_email(email) is not None
    assert account_emails == []


async def test_without_a_customer_nothing_changes(client, db_session, promote_role, account_emails):
    """Existing integrations (Ovigo) send no `customer` and must see the
    exact behaviour they were built against."""
    headers, _, product = await _funded_partner(client, db_session, promote_role)
    res = await client.post("/api/v1/partner/orders", json={"product_id": product.id}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["customer_email"] is None

    async with AsyncSessionLocal() as s:
        owner = await s.get(User, (await _order(res.json()["order_id"])).beneficiary_id)
    assert owner.email.endswith("@customer.esim.local")
    await asyncio.sleep(0.3)
    assert account_emails == []


async def test_a_refused_order_opens_no_account(client, db_session, promote_role, account_emails):
    suffix = uuid.uuid4().hex[:6]
    headers, _, _ = await _make_partner(client, db_session, promote_role, suffix)  # wallet left empty
    product = await create_test_product(db_session, price=Decimal("10.0000"))
    email = _email("broke")

    res = await client.post("/api/v1/partner/orders", json={
        "product_id": product.id, "customer": {"email": email},
    }, headers=headers)
    assert res.status_code == 400
    assert await _user_by_email(email) is None


async def test_a_bad_email_is_refused(client, db_session, promote_role, account_emails):
    headers, _, product = await _funded_partner(client, db_session, promote_role)
    res = await client.post("/api/v1/partner/orders", json={
        "product_id": product.id, "customer": {"email": "not-an-email"},
    }, headers=headers)
    assert res.status_code == 422


async def test_a_retry_must_be_for_the_same_customer(client, db_session, promote_role, account_emails):
    headers, user_id, product = await _funded_partner(client, db_session, promote_role)
    email = _email("retry")
    body = {"product_id": product.id, "customer_reference": "r-1", "customer": {"email": email}}

    first = await client.post("/api/v1/partner/orders", json=body, headers=headers)
    assert first.status_code == 200, first.text

    again = await client.post("/api/v1/partner/orders", json=body, headers=headers)
    assert again.status_code == 200, again.text
    assert again.json()["idempotent_replay"] is True
    assert again.json()["order_id"] == first.json()["order_id"]

    other = await client.post("/api/v1/partner/orders", json={**body, "customer": {"email": _email("other")}},
                              headers=headers)
    assert other.status_code == 409, other.text


async def test_a_named_customer_is_told_the_esim_is_ready(client, db_session, promote_role, account_emails):
    headers, _, product = await _funded_partner(client, db_session, promote_role)
    email = _email("pushme")
    res = await client.post("/api/v1/partner/orders", json={
        "product_id": product.id, "customer": {"email": email},
    }, headers=headers)
    assert res.status_code == 200, res.text

    user = await _user_by_email(email)
    assert await _pushes(user.id) == ["ESIM_READY"]


async def test_a_placeholder_customer_is_never_notified(client, db_session, promote_role, account_emails):
    headers, _, product = await _funded_partner(client, db_session, promote_role)
    res = await client.post("/api/v1/partner/orders", json={"product_id": product.id}, headers=headers)
    assert res.status_code == 200, res.text
    order = await _order(res.json()["order_id"])
    assert await _pushes(order.beneficiary_id, wait=1.0) == []
