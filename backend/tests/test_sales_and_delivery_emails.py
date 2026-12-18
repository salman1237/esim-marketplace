"""Successful sales, and getting the eSIM email to everyone who should have it.

From the first real sale on triptel.co (2026-12-18):
- the admin revenue card summed every order row, so two abandoned ShurjoPay
  checkouts showed as ৳1754.04 of revenue before a single taka was paid;
- the dashboard's eSIM list was full of those unpaid PENDING rows;
- one ~30 s stall on the mail host meant the customer never got their QR
  email, because sending was tried exactly once;
- the merchant who sold the eSIM got no email at all;
- the eSIM Access webhook lost a race with the order page's poll and
  answered 500.
"""
import asyncio
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiosmtplib
import pytest
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.models.order import Order, OrderStatus, PaymentMethod
from app.services import email_svc
from app.services.email_svc import EmailService
from app.services.esim_search_svc import search_esims
from conftest import create_test_product, register_and_login

pytestmark = pytest.mark.asyncio


def _order(user_id, product, status, amount="7.55", buyer_id=None, **extra):
    return Order(
        order_no=f"ORD-{uuid.uuid4().hex[:8].upper()}",
        buyer_id=buyer_id or user_id, beneficiary_id=user_id, product_id=product.id,
        total_amount=Decimal(amount), currency="USD", payment_method=PaymentMethod.SHURJOPAY,
        status=status, **extra,
    )


# --- Revenue card -----------------------------------------------------------

async def test_revenue_and_order_count_cover_successful_sales_only(client, db_session, promote_role):
    admin = await register_and_login(client, "salesadmin")
    await promote_role(admin["user_id"], "SUPER_ADMIN")
    customer = await register_and_login(client, "salescust")
    product = await create_test_product(db_session)

    before = (await client.get("/api/v1/admin/stats", headers=admin["headers"])).json()

    db_session.add_all([
        _order(customer["user_id"], product, OrderStatus.COMPLETED, "6.22"),
        # Checkout opened the payment page and the customer never paid.
        _order(customer["user_id"], product, OrderStatus.PENDING, "100.00"),
        _order(customer["user_id"], product, OrderStatus.PENDING, "100.00"),
        # Paid, failed, refunded: not revenue either.
        _order(customer["user_id"], product, OrderStatus.FAILED, "50.00"),
        _order(customer["user_id"], product, OrderStatus.CANCELLED, "50.00"),
    ])
    await db_session.commit()

    after = (await client.get("/api/v1/admin/stats", headers=admin["headers"])).json()
    assert after["total_orders"] - before["total_orders"] == 1
    assert round(after["total_revenue"] - before["total_revenue"], 2) == 6.22
    assert after["currency"] == settings.BASE_CURRENCY


# --- Quick track list -------------------------------------------------------

async def test_the_dashboard_list_shows_successful_orders_but_search_finds_any(client, db_session):
    customer = await register_and_login(client, "trackcust")
    product = await create_test_product(db_session)
    paid = _order(customer["user_id"], product, OrderStatus.COMPLETED)
    abandoned = _order(customer["user_id"], product, OrderStatus.PENDING)
    db_session.add_all([paid, abandoned])
    await db_session.commit()

    listed = await search_esims(db_session)
    assert {i["order_status"] for i in listed["items"]} <= {"COMPLETED"}

    # Support searching for a customer still finds their stuck order.
    found = await search_esims(db_session, query=customer["email"])
    assert {i["order_no"] for i in found["items"]} == {paid.order_no, abandoned.order_no}

    # An explicit status filter is still honoured.
    pending = await search_esims(db_session, status="PENDING", query=customer["email"])
    assert [i["order_no"] for i in pending["items"]] == [abandoned.order_no]


# --- Who gets the eSIM email ------------------------------------------------

def _profile():
    return SimpleNamespace(
        iccid="89852342022478218064", lpa_string="LPA:1$rsp.example.test$ABC",
        supplier_reference="B26121806280003", share_token="a" * 32,
    )


async def _confirmation_recipients(db_session, order, product):
    import app.services.order_fulfilment as fulfilment

    sent_to, sale = [], {}

    async def fake_send(db, to_email, *args, **kwargs):
        sent_to.append(to_email)

    with patch.object(fulfilment.EmailService, "send_order_confirmation", AsyncMock(side_effect=fake_send)), \
         patch.object(fulfilment.notify_svc, "transaction", MagicMock(side_effect=lambda **kw: sale.update(kw))):
        await fulfilment._send_confirmation(db_session, order, product, _profile())
    return sent_to, sale


async def test_a_merchant_sale_emails_the_customer_and_the_merchant(client, db_session):
    customer = await register_and_login(client, "mcustomer")
    merchant = await register_and_login(client, "mseller")
    product = await create_test_product(db_session)
    order = _order(customer["user_id"], product, OrderStatus.COMPLETED, "6.22", buyer_id=merchant["user_id"])
    db_session.add(order)
    await db_session.commit()

    sent_to, sale = await _confirmation_recipients(db_session, order, product)
    assert sent_to == [customer["email"], merchant["email"]]
    # Stored amounts are EUR whatever the product row says (here "USD").
    assert (sale["amount"], sale["currency"]) == ("6.22", settings.BASE_CURRENCY)


async def test_a_customer_buying_for_themselves_gets_one_email(client, db_session):
    customer = await register_and_login(client, "selfbuyer")
    product = await create_test_product(db_session)
    order = _order(customer["user_id"], product, OrderStatus.COMPLETED)
    db_session.add(order)
    await db_session.commit()

    sent_to, _ = await _confirmation_recipients(db_session, order, product)
    assert sent_to == [customer["email"]]


# --- Retrying a mail server that stalled ------------------------------------

@pytest.fixture
async def smtp(monkeypatch):
    # Retries scheduled by earlier tests (any test whose mail failed to a
    # fake host) are still sleeping in this event loop; left alone they
    # would wake up inside these tests and hit the patched sender.
    for task in list(email_svc._retry_tasks):
        task.cancel()
    await asyncio.gather(*list(email_svc._retry_tasks), return_exceptions=True)
    email_svc._retry_tasks.clear()

    monkeypatch.setattr(settings, "SMTP_HOST", "mail.example.test", raising=False)
    monkeypatch.setattr(settings, "SMTP_USERNAME", "hello@example.test", raising=False)
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "secret", raising=False)
    monkeypatch.setattr(settings, "SMTP_PORT", 465, raising=False)
    monkeypatch.setattr(email_svc, "RETRY_DELAYS_SECONDS", (0, 0), raising=False)


async def _drain_retries():
    while email_svc._retry_tasks:
        await asyncio.gather(*list(email_svc._retry_tasks), return_exceptions=True)


def _sends_to(sender, address):
    return [c for c in sender.await_args_list if c.args[0]["To"] == address]


async def test_a_stalled_server_is_tried_again_and_the_email_goes_out(smtp):
    stalled = []

    async def stall_once(message, **kwargs):
        # Only this test's message stalls, and only the first time.
        if message["To"] == "customer@example.test" and not stalled:
            stalled.append(True)
            raise aiosmtplib.SMTPTimeoutError("Timed out waiting for server response")

    sender = AsyncMock(side_effect=stall_once)
    with patch("app.services.email_svc.aiosmtplib.send", sender):
        first = await EmailService._send("customer@example.test", "Your eSIM is ready", "<p>QR</p>")
        await _drain_retries()
    assert first is False
    sends = _sends_to(sender, "customer@example.test")
    assert len(sends) == 2
    # The retry sends the very same message, blind copy included.
    assert sends[0].args[0] is sends[1].args[0]
    assert sends[1].kwargs["recipients"] == sends[0].kwargs["recipients"]


async def test_retries_stop_after_the_last_wait(smtp):
    sender = AsyncMock(side_effect=ConnectionResetError("reset"))
    with patch("app.services.email_svc.aiosmtplib.send", sender):
        await EmailService._send("customer@example.test", "Subject", "<p>x</p>")
        await _drain_retries()
    assert len(_sends_to(sender, "customer@example.test")) == 1 + len(email_svc.RETRY_DELAYS_SECONDS)


async def test_a_permanent_rejection_is_not_retried(smtp):
    sender = AsyncMock(side_effect=aiosmtplib.SMTPAuthenticationError(535, "bad credentials"))
    with patch("app.services.email_svc.aiosmtplib.send", sender):
        await EmailService._send("customer@example.test", "Subject", "<p>x</p>")
        await _drain_retries()
    assert len(_sends_to(sender, "customer@example.test")) == 1


async def test_the_admin_test_button_is_never_resent_behind_its_back(smtp):
    sender = AsyncMock(side_effect=aiosmtplib.SMTPTimeoutError("timed out"))
    with patch("app.services.email_svc.aiosmtplib.send", sender):
        await EmailService._send("admin@example.test", "Triptel email test", "<p>x</p>", retry=False)
        await _drain_retries()
    assert len(_sends_to(sender, "admin@example.test")) == 1


# --- The webhook losing the race to the order page --------------------------

async def test_the_webhook_answers_quietly_when_the_order_was_just_completed_elsewhere(client, db_session):
    import app.services.order_fulfilment as fulfilment

    customer = await register_and_login(client, "racecust")
    product = await create_test_product(db_session)
    trx = f"B{uuid.uuid4().hex[:14].upper()}"
    order = _order(customer["user_id"], product, OrderStatus.PROCESSING, external_trx_id=trx)
    db_session.add(order)
    await db_session.commit()

    lost_race = IntegrityError("INSERT INTO esim_profiles", {}, Exception("esim_profiles_order_id_key"))
    finish = AsyncMock(side_effect=lost_race)
    with patch.object(fulfilment, "complete_from_supplier_trx", AsyncMock(return_value=_profile())), \
         patch.object(fulfilment, "_finish", finish):
        assert await fulfilment.try_complete_order_from_webhook(trx) is False
    finish.assert_awaited_once()
