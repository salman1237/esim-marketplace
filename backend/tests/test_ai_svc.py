"""FR-C506/C508-C511/C513-C516: the AI assistant's tool loop, the cards it
can post, and the one-way handoff rules (Rules.md: ai_enabled only ever
goes true->false automatically; only staff turns it back on).

Azure is mocked at httpx.AsyncClient.post with a scripted sequence of
model turns - a tool call, then the final JSON answer.
"""
import asyncio
import json
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.catalog import Country, Product
from app.models.order import Order, OrderStatus, PaymentMethod
from app.models.support import SupportTicket
from app.services import ai_svc
from conftest import create_test_product, register_and_login

pytestmark = pytest.mark.asyncio

_real_maybe_auto_reply = ai_svc.maybe_auto_reply


@pytest.fixture(autouse=True)
def _no_background_reply(monkeypatch):
    """Opening a ticket starts a background reply, which now decides whether
    the assistant is configured itself (an admin setting). These tests drive
    reply()/generate_and_post directly with a scripted model, so a stray
    background run would eat that script."""
    monkeypatch.setattr(ai_svc, "maybe_auto_reply", lambda *a, **k: None)


def _configure_azure(monkeypatch):
    monkeypatch.setattr(settings, "AZURE_OPENAI_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(settings, "AZURE_OPENAI_ENDPOINT", "https://fake.openai.azure.com", raising=False)
    monkeypatch.setattr(settings, "AZURE_OPENAI_CHAT_DEPLOYMENT", "gpt-5-mini", raising=False)


def _resp(message: dict):
    r = MagicMock()
    r.raise_for_status = lambda: None
    r.json = lambda: {"choices": [{"message": message}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
    return r


def _tool_call(name: str, args: dict, call_id: str = "call_1"):
    return _resp({"content": None, "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
    ]})


def _final(**kw):
    payload = {"reply": "", "show_package_refs": [], "show_order_refs": [], "needs_human": False, **kw}
    return _resp({"content": json.dumps(payload)})


async def _open_ticket(client, user, subject="Need an eSIM", body="Show me packages"):
    res = await client.post(
        "/api/v1/support/tickets",
        data={"subject": subject, "body": body, "category": "ESIM"},
        headers=user["headers"],
    )
    assert res.status_code == 200, res.text
    return res.json()


async def _thread(client, user, ticket_id):
    return (await client.get(f"/api/v1/support/tickets/{ticket_id}", headers=user["headers"])).json()


async def _order(db_session, user_id, product):
    order = Order(
        order_no=f"ORD-TEST-{uuid.uuid4().hex[:10].upper()}", buyer_id=user_id, beneficiary_id=user_id,
        product_id=product.id, total_amount=product.retail_price, currency="EUR",
        payment_method=PaymentMethod.WALLET, status=OrderStatus.PROCESSING,
    )
    db_session.add(order)
    await db_session.commit()
    return order


# --- the reply call itself --------------------------------------------------

async def test_reply_returns_none_when_azure_is_not_configured(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "AZURE_OPENAI_API_KEY", "", raising=False)
    user = await register_and_login(client, "aiunconfigured")
    opened = await _open_ticket(client, user)
    ticket = await db_session.get(SupportTicket, opened["id"])
    assert await ai_svc.reply(db_session, ticket, [{"role": "user", "content": "hi"}]) is None


async def test_reply_returns_none_on_a_malformed_response(client, db_session, monkeypatch):
    user = await register_and_login(client, "aimalformed")
    opened = await _open_ticket(client, user)
    _configure_azure(monkeypatch)
    ticket = await db_session.get(SupportTicket, opened["id"])
    with patch("httpx.AsyncClient.post", AsyncMock(return_value=_resp({"content": "not json"}))):
        assert await ai_svc.reply(db_session, ticket, [{"role": "user", "content": "hi"}]) is None


async def test_reply_only_shows_ids_its_own_tools_returned(client, db_session, monkeypatch):
    """A ref the model invents, or a raw id it remembers from somewhere, is
    dropped - only packages a search in this very run returned can become
    cards."""
    user = await register_and_login(client, "aiidallowlist")
    product = await create_test_product(db_session)
    country = await db_session.get(Country, product.country_id)
    opened = await _open_ticket(client, user)
    _configure_azure(monkeypatch)
    ticket = await db_session.get(SupportTicket, opened["id"])

    script = [
        _tool_call("search_packages", {"country": country.name_en}),
        _final(reply="Here you go", show_package_refs=["P1", "P99", product.id]),
    ]
    with patch("httpx.AsyncClient.post", AsyncMock(side_effect=script)):
        result = await ai_svc.reply(db_session, ticket, [{"role": "user", "content": "packages?"}])
    assert result["product_ids"] == [product.id]
    assert result["needs_human"] is False


# --- posting: cards ---------------------------------------------------------

async def test_listing_a_destinations_packages_posts_one_message_with_every_card(client, db_session, monkeypatch):
    """The reported problem: "show me Bangladesh packages" must come back as
    the actual cards (each with Buy Now), not a sentence."""
    user = await register_and_login(client, "aiproductlist")
    first = await create_test_product(db_session, price=Decimal("4.00"))
    country = await db_session.get(Country, first.country_id)
    second = Product(
        country_id=country.id, title_en="Second pack", data_amount_gb=Decimal("10"), validity_days=30,
        cost_price=Decimal("1"), retail_price=Decimal("8.00"), currency="USD", is_active=True,
    )
    db_session.add(second)
    await db_session.commit()
    opened = await _open_ticket(client, user, body=f"show me all {country.name_en} packages")
    _configure_azure(monkeypatch)

    script = [
        _tool_call("search_packages", {"country": country.name_en}),
        _final(reply="Here are both packages - the first is the cheapest.", show_package_refs=["P1", "P2"]),
    ]
    with patch("httpx.AsyncClient.post", AsyncMock(side_effect=script)):
        await ai_svc.generate_and_post(db_session, opened["id"])

    thread = await _thread(client, user, opened["id"])
    assert len(thread["messages"]) == 2
    ai = thread["messages"][1]
    assert ai["sender_type"] == "AI"
    assert ai["message_type"] == "PRODUCT_LIST"
    assert ai["body"] == "Here are both packages - the first is the cheapest."
    assert [p["id"] for p in ai["shared_products"]] == [first.id, second.id]
    assert all(p["country_slug"] for p in ai["shared_products"])
    assert all(p["currency"] == "EUR" for p in ai["shared_products"])
    # An answered ticket waits on the customer, not in staff's "needs a reply".
    assert thread["status"] == "ANSWERED"
    assert thread["ai_enabled"] is True


async def test_a_single_recommendation_posts_a_single_package_card(client, db_session, monkeypatch):
    user = await register_and_login(client, "aisingleproduct")
    product = await create_test_product(db_session)
    country = await db_session.get(Country, product.country_id)
    opened = await _open_ticket(client, user, body="cheapest one?")
    _configure_azure(monkeypatch)

    script = [
        _tool_call("search_packages", {"country": country.name_en, "sort": "price_asc", "limit": 1}),
        _final(reply="P1 is the cheapest.", show_package_refs=["P1"]),
    ]
    with patch("httpx.AsyncClient.post", AsyncMock(side_effect=script)):
        await ai_svc.generate_and_post(db_session, opened["id"])

    ai = (await _thread(client, user, opened["id"]))["messages"][1]
    assert ai["message_type"] == "PRODUCT_SHARE"
    assert ai["shared_product"]["id"] == product.id
    # A ref the model leaked into its text never reaches the customer.
    assert ai["body"] == "3 GB / 15 days is the cheapest."


async def test_latest_order_question_posts_that_orders_card(client, db_session, monkeypatch):
    user = await register_and_login(client, "ailatestorder")
    product = await create_test_product(db_session)
    order = await _order(db_session, user["user_id"], product)
    opened = await _open_ticket(client, user, body="what's happening with my latest order?")
    _configure_azure(monkeypatch)

    script = [
        _tool_call("get_my_orders", {"limit": 1}),
        _final(reply="It's still being prepared - that's normal.", show_order_refs=["O1"]),
    ]
    with patch("httpx.AsyncClient.post", AsyncMock(side_effect=script)):
        await ai_svc.generate_and_post(db_session, opened["id"])

    ai = (await _thread(client, user, opened["id"]))["messages"][1]
    assert ai["message_type"] == "ORDER_SHARE"
    assert ai["shared_order"]["id"] == order.id
    assert ai["body"] == "It's still being prepared - that's normal."


async def test_show_me_my_orders_posts_a_card_per_order_text_on_the_first(client, db_session, monkeypatch):
    user = await register_and_login(client, "aiordercards")
    product = await create_test_product(db_session)
    a = await _order(db_session, user["user_id"], product)
    b = await _order(db_session, user["user_id"], product)
    opened = await _open_ticket(client, user, body="show me my orders")
    _configure_azure(monkeypatch)

    script = [_tool_call("get_my_orders", {"limit": 5}), _final(reply="You have 2 orders.", show_order_refs=["O1", "O2"])]
    with patch("httpx.AsyncClient.post", AsyncMock(side_effect=script)):
        await ai_svc.generate_and_post(db_session, opened["id"])

    ai = (await _thread(client, user, opened["id"]))["messages"][1:]
    assert [m["message_type"] for m in ai] == ["ORDER_SHARE", "ORDER_SHARE"]
    assert {m["shared_order"]["id"] for m in ai} == {a.id, b.id}
    assert ai[0]["body"] == "You have 2 orders."


async def test_the_ai_can_never_show_another_customers_order(client, db_session, monkeypatch):
    user = await register_and_login(client, "aiotherorderme")
    stranger = await register_and_login(client, "aiotherorderthem")
    product = await create_test_product(db_session)
    theirs = await _order(db_session, stranger["user_id"], product)
    opened = await _open_ticket(client, user, body=f"status of {theirs.order_no}?")
    _configure_azure(monkeypatch)

    script = [
        _tool_call("get_order", {"order_no": theirs.order_no}),
        _final(reply="I couldn't find that order on your account.", show_order_refs=["O1", theirs.id]),
    ]
    with patch("httpx.AsyncClient.post", AsyncMock(side_effect=script)):
        await ai_svc.generate_and_post(db_session, opened["id"])

    ai = (await _thread(client, user, opened["id"]))["messages"][1]
    assert ai["message_type"] == "TEXT"
    assert ai["shared_order"] is None


# --- handoff ----------------------------------------------------------------

async def test_needs_human_posts_the_canned_message_and_disables_ai(client, db_session, monkeypatch):
    """FR-C510: the model's own free text ("sure, refunding now") is never
    posted on a handoff; the ticket goes back to staff immediately."""
    user = await register_and_login(client, "aihandoffuser")
    opened = await _open_ticket(client, user, body="refund my order please")
    _configure_azure(monkeypatch)

    with patch("httpx.AsyncClient.post", AsyncMock(return_value=_final(reply="Sure, refunding now.", needs_human=True))):
        await ai_svc.generate_and_post(db_session, opened["id"])

    thread = await _thread(client, user, opened["id"])
    assert thread["messages"][1]["body"] == ai_svc.HANDOFF_MESSAGE
    assert thread["ai_enabled"] is False
    assert thread["status"] == "OPEN"


async def test_handoff_message_follows_the_customers_language(client, db_session, monkeypatch):
    user = await register_and_login(client, "aihandoffbn")
    opened = await _open_ticket(client, user, body="আমার টাকা ফেরত চাই")
    _configure_azure(monkeypatch)

    with patch("httpx.AsyncClient.post", AsyncMock(return_value=_final(needs_human=True))):
        await ai_svc.generate_and_post(db_session, opened["id"])

    assert (await _thread(client, user, opened["id"]))["messages"][1]["body"] == ai_svc.HANDOFF_MESSAGE_BN


async def test_skips_a_ticket_ai_is_off_for(client, db_session, monkeypatch):
    """The fresh-read re-check inside generate_and_post."""
    user = await register_and_login(client, "aialreadyoff")
    opened = await _open_ticket(client, user)
    ticket = await db_session.get(SupportTicket, opened["id"])
    ticket.ai_enabled = False
    await db_session.commit()
    _configure_azure(monkeypatch)

    fake = AsyncMock(return_value=_final(reply="should never be called"))
    with patch("httpx.AsyncClient.post", fake):
        await ai_svc.generate_and_post(db_session, opened["id"])
    assert fake.await_count == 0
    assert len((await _thread(client, user, opened["id"]))["messages"]) == 1


async def test_skips_when_the_newest_message_is_already_answered(client, db_session, monkeypatch):
    """Two quick customer messages -> two triggers; the second run sees the
    AI already answered and stays quiet instead of replying twice."""
    user = await register_and_login(client, "aialreadyanswered")
    opened = await _open_ticket(client, user)
    _configure_azure(monkeypatch)

    with patch("httpx.AsyncClient.post", AsyncMock(return_value=_final(reply="First answer"))):
        await ai_svc.generate_and_post(db_session, opened["id"])
    second = AsyncMock(return_value=_final(reply="Duplicate answer"))
    with patch("httpx.AsyncClient.post", second):
        await ai_svc.generate_and_post(db_session, opened["id"])

    assert second.await_count == 0
    assert [m["body"] for m in (await _thread(client, user, opened["id"]))["messages"]] == ["Show me packages", "First answer"]


async def test_follow_ups_see_the_earlier_cards(client, db_session, monkeypatch):
    """History sent to the model spells out earlier cards by name, so
    "the second one" has something to refer to."""
    user = await register_and_login(client, "aifollowup")
    product = await create_test_product(db_session)
    country = await db_session.get(Country, product.country_id)
    opened = await _open_ticket(client, user)
    _configure_azure(monkeypatch)

    script = [
        _tool_call("search_packages", {"country": country.name_en}),
        _final(reply="Here it is.", show_package_refs=["P1"]),
    ]
    with patch("httpx.AsyncClient.post", AsyncMock(side_effect=script)):
        await ai_svc.generate_and_post(db_session, opened["id"])
    await client.post(f"/api/v1/support/tickets/{opened['id']}/messages", data={"body": "is that one good?"},
                      headers=user["headers"])

    fake = AsyncMock(return_value=_final(reply="Yes."))
    with patch("httpx.AsyncClient.post", fake):
        await ai_svc.generate_and_post(db_session, opened["id"])
    sent = fake.await_args.kwargs["json"]["messages"]
    assert any(product.title_en in (m.get("content") or "") and m["role"] == "assistant" for m in sent)
    assert sent[-1] == {"role": "user", "content": "is that one good?"}


# --- staff rules and wiring -------------------------------------------------

async def test_first_staff_message_permanently_disables_ai(client, db_session, promote_role):
    """FR-C509: one-way, in the same transaction as the staff reply."""
    customer = await register_and_login(client, "aihandoffcust")
    admin = await register_and_login(client, "aihandoffstaff")
    await promote_role(admin["user_id"], "ADMIN")
    opened = await _open_ticket(client, customer)
    assert opened["ai_enabled"] is True

    res = await client.post(f"/api/v1/support/tickets/{opened['id']}/messages",
                            data={"body": "A human is looking into this now."}, headers=admin["headers"])
    assert res.status_code == 200, res.text
    assert res.json()["ai_enabled"] is False


async def test_ai_resume_turns_it_back_on_staff_only(client, db_session, promote_role):
    customer = await register_and_login(client, "airesumecust")
    admin = await register_and_login(client, "airesumestaff")
    await promote_role(admin["user_id"], "ADMIN")
    opened = await _open_ticket(client, customer)

    forbidden = await client.post(f"/api/v1/support/tickets/{opened['id']}/ai-resume", headers=customer["headers"])
    assert forbidden.status_code == 403

    await client.post(f"/api/v1/support/tickets/{opened['id']}/messages", data={"body": "Taking over."},
                      headers=admin["headers"])
    resumed = await client.post(f"/api/v1/support/tickets/{opened['id']}/ai-resume", headers=admin["headers"])
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["ai_enabled"] is True


async def test_maybe_auto_reply_skips_staff_messages_and_disabled_tickets(monkeypatch):
    """Whether the assistant is configured and switched on is an admin
    setting, checked inside generate_and_post (before the typing
    indicator) - see test_ai_assistant_config.py."""
    calls = []

    async def _fake(db, ticket_id):
        calls.append(ticket_id)

    monkeypatch.setattr(ai_svc, "generate_and_post", _fake)
    _configure_azure(monkeypatch)
    _real_maybe_auto_reply("t1", is_customer_message=False, ai_enabled=True)
    _real_maybe_auto_reply("t2", is_customer_message=True, ai_enabled=False)
    await asyncio.sleep(0)
    assert calls == []

    _real_maybe_auto_reply("t3", is_customer_message=True, ai_enabled=True)
    await asyncio.sleep(0)
    assert calls == ["t3"]


async def test_posting_a_message_triggers_the_auto_reply_wiring_correctly(client, db_session, promote_role, monkeypatch):
    calls = []
    monkeypatch.setattr(
        ai_svc, "maybe_auto_reply",
        lambda ticket_id, *, is_customer_message, ai_enabled: calls.append((is_customer_message, ai_enabled)),
    )
    customer = await register_and_login(client, "aiwiringcust")
    admin = await register_and_login(client, "aiwiringstaff")
    await promote_role(admin["user_id"], "ADMIN")

    opened = await _open_ticket(client, customer)
    assert calls[-1] == (True, True)

    await client.post(f"/api/v1/support/tickets/{opened['id']}/messages", data={"body": "Staff reply"},
                      headers=admin["headers"])
    assert calls[-1] == (False, False)

    await client.post(f"/api/v1/support/tickets/{opened['id']}/messages", data={"body": "Customer reply"},
                      headers=customer["headers"])
    assert calls[-1] == (True, False)
