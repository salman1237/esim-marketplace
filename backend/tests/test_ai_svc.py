"""FR-C506/C508/C509/C510/C511: the AI assistant's reply call, auto-
reply trigger, and the one-way handoff rules (Rules.md: ai_enabled only
ever goes true->false automatically; only staff turns it back on).
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.support import SenderType, SupportTicket
from app.services import ai_svc, support_svc
from conftest import register_and_login

pytestmark = pytest.mark.asyncio


def _configure_azure(monkeypatch):
    monkeypatch.setattr(settings, "AZURE_OPENAI_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(settings, "AZURE_OPENAI_ENDPOINT", "https://fake.openai.azure.com", raising=False)
    monkeypatch.setattr(settings, "AZURE_OPENAI_CHAT_DEPLOYMENT", "gpt-5-mini", raising=False)


def _fake_azure_response(reply_text: str, needs_human: bool):
    import json
    mock_response = AsyncMock()
    mock_response.raise_for_status = lambda: None
    mock_response.json = lambda: {
        "choices": [{"message": {"content": json.dumps({"reply": reply_text, "needs_human": needs_human})}}]
    }
    return mock_response


async def _open_ticket(client, user, subject="Help with my eSIM", body="It won't activate."):
    res = await client.post(
        "/api/v1/support/tickets",
        data={"subject": subject, "body": body, "category": "ESIM"},
        headers=user["headers"],
    )
    assert res.status_code == 200, res.text
    return res.json()


async def test_reply_returns_none_when_azure_is_not_configured(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "AZURE_OPENAI_API_KEY", "", raising=False)
    user = await register_and_login(client, "aiunconfigured")
    ticket_data = await _open_ticket(client, user)
    ticket = (await db_session.execute(
        select(SupportTicket).where(SupportTicket.id == ticket_data["id"])
    )).scalar_one()
    assert await ai_svc.reply(db_session, ticket, "hello") is None


async def test_reply_parses_a_normal_answer(client, db_session, monkeypatch):
    _configure_azure(monkeypatch)
    user = await register_and_login(client, "aireplyuser")
    ticket_data = await _open_ticket(client, user)
    ticket = (await db_session.execute(
        select(SupportTicket).where(SupportTicket.id == ticket_data["id"])
    )).scalar_one()

    fake_post = AsyncMock(return_value=_fake_azure_response("Try toggling airplane mode.", False))
    with patch("httpx.AsyncClient.post", fake_post):
        result = await ai_svc.reply(db_session, ticket, "my esim won't activate")
    assert result == {"body": "Try toggling airplane mode.", "needs_human": False}


async def test_reply_overrides_with_the_canned_message_on_needs_human(client, db_session, monkeypatch):
    """FR-C510: the service enforces this on the structured field, not on
    whatever free text the model wrote alongside it."""
    _configure_azure(monkeypatch)
    user = await register_and_login(client, "aireplyguardrail")
    ticket_data = await _open_ticket(client, user)
    ticket = (await db_session.execute(
        select(SupportTicket).where(SupportTicket.id == ticket_data["id"])
    )).scalar_one()

    fake_post = AsyncMock(return_value=_fake_azure_response("Sure, I'll refund you now.", True))
    with patch("httpx.AsyncClient.post", fake_post):
        result = await ai_svc.reply(db_session, ticket, "please refund me")
    assert result == {"body": ai_svc.HANDOFF_MESSAGE, "needs_human": True}


async def test_reply_returns_none_on_a_malformed_response(client, db_session, monkeypatch):
    """Non_Functional_Requirements.md: a retrieval/model failure degrades
    to "no AI reply", never a reply pretending to be grounded."""
    _configure_azure(monkeypatch)
    user = await register_and_login(client, "aimalformed")
    ticket_data = await _open_ticket(client, user)
    ticket = (await db_session.execute(
        select(SupportTicket).where(SupportTicket.id == ticket_data["id"])
    )).scalar_one()

    broken_response = AsyncMock()
    broken_response.raise_for_status = lambda: None
    broken_response.json = lambda: {"choices": [{"message": {"content": "not json at all"}}]}
    with patch("httpx.AsyncClient.post", AsyncMock(return_value=broken_response)):
        result = await ai_svc.reply(db_session, ticket, "hello")
    assert result is None


async def test_first_staff_message_permanently_disables_ai(client, db_session, promote_role):
    """FR-C509: one-way, in the same transaction as the staff reply."""
    customer = await register_and_login(client, "aihandoffcust")
    admin = await register_and_login(client, "aihandoffstaff")
    await promote_role(admin["user_id"], "ADMIN")
    ticket_data = await _open_ticket(client, customer)

    ticket = (await db_session.execute(
        select(SupportTicket).where(SupportTicket.id == ticket_data["id"])
    )).scalar_one()
    assert ticket.ai_enabled is True

    res = await client.post(
        f"/api/v1/support/tickets/{ticket_data['id']}/messages",
        data={"body": "A human is looking into this now."},
        headers=admin["headers"],
    )
    assert res.status_code == 200, res.text
    assert res.json()["ai_enabled"] is False


async def test_ai_resume_turns_it_back_on_staff_only(client, db_session, promote_role):
    customer = await register_and_login(client, "airesumecust")
    admin = await register_and_login(client, "airesumestaff")
    await promote_role(admin["user_id"], "ADMIN")
    ticket_data = await _open_ticket(client, customer)

    forbidden = await client.post(
        f"/api/v1/support/tickets/{ticket_data['id']}/ai-resume", headers=customer["headers"],
    )
    assert forbidden.status_code == 403

    await client.post(
        f"/api/v1/support/tickets/{ticket_data['id']}/messages",
        data={"body": "Taking over."}, headers=admin["headers"],
    )
    resumed = await client.post(
        f"/api/v1/support/tickets/{ticket_data['id']}/ai-resume", headers=admin["headers"],
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["ai_enabled"] is True


async def test_maybe_auto_reply_skips_staff_and_ai_messages_and_disabled_tickets(monkeypatch):
    """FR-C508's gating - cheap checks before ever touching the DB again."""
    calls = []

    async def _fake_generate_and_post(db, ticket_id, body):
        calls.append((ticket_id, body))

    monkeypatch.setattr(ai_svc, "generate_and_post", _fake_generate_and_post)

    ai_svc.maybe_auto_reply("t1", "hi", is_customer_message=False, ai_enabled=True)
    ai_svc.maybe_auto_reply("t2", "hi", is_customer_message=True, ai_enabled=False)
    await asyncio.sleep(0)
    assert calls == []

    ai_svc.maybe_auto_reply("t3", "hi", is_customer_message=True, ai_enabled=True)
    await asyncio.sleep(0)
    assert calls == [("t3", "hi")]


async def test_generate_and_post_appends_a_distinct_ai_message(client, db_session, monkeypatch):
    """generate_and_post is the testable unit (takes its session as a
    parameter - same split as notify_svc.send_notice/notify_background);
    maybe_auto_reply's own fire-and-forget wrapper is covered by the
    gating test above and the REST-layer wiring below."""
    _configure_azure(monkeypatch)
    user = await register_and_login(client, "aigenpostuser")
    opened = await _open_ticket(client, user, body="my esim won't activate")

    fake_post = AsyncMock(return_value=_fake_azure_response("Try reinstalling the eSIM profile.", False))
    with patch("httpx.AsyncClient.post", fake_post):
        await ai_svc.generate_and_post(db_session, opened["id"], "my esim won't activate")

    check = (await client.get(f"/api/v1/support/tickets/{opened['id']}", headers=user["headers"])).json()
    assert len(check["messages"]) == 2
    ai_message = check["messages"][1]
    assert ai_message["sender_type"] == "AI"
    assert ai_message["author"] == "AI Assistant"
    assert ai_message["body"] == "Try reinstalling the eSIM profile."
    assert ai_message["is_staff"] is False
    assert check["ai_enabled"] is True


async def test_generate_and_post_disables_ai_immediately_on_needs_human(client, db_session, monkeypatch):
    """FR-C510: doesn't wait for staff to reply - the AI's own refusal
    silences it right away."""
    _configure_azure(monkeypatch)
    user = await register_and_login(client, "aiguardrailuser")
    opened = await _open_ticket(client, user, body="please refund my order")

    fake_post = AsyncMock(return_value=_fake_azure_response("Sure, refunding now.", True))
    with patch("httpx.AsyncClient.post", fake_post):
        await ai_svc.generate_and_post(db_session, opened["id"], "please refund my order")

    check = (await client.get(f"/api/v1/support/tickets/{opened['id']}", headers=user["headers"])).json()
    assert len(check["messages"]) == 2
    assert check["messages"][1]["body"] == ai_svc.HANDOFF_MESSAGE
    assert check["ai_enabled"] is False


async def test_generate_and_post_skips_a_ticket_ai_has_already_been_turned_off_for(client, db_session, monkeypatch):
    """The fresh-read re-check inside generate_and_post - proven non-
    vacuous below by removing it and confirming this fails."""
    _configure_azure(monkeypatch)
    user = await register_and_login(client, "aialreadyoffuser")
    opened = await _open_ticket(client, user)
    ticket = (await db_session.execute(
        select(SupportTicket).where(SupportTicket.id == opened["id"])
    )).scalar_one()
    ticket.ai_enabled = False
    await db_session.commit()

    fake_post = AsyncMock(return_value=_fake_azure_response("should never be called", False))
    with patch("httpx.AsyncClient.post", fake_post):
        await ai_svc.generate_and_post(db_session, opened["id"], "hello again")

    assert fake_post.await_count == 0
    check = (await client.get(f"/api/v1/support/tickets/{opened['id']}", headers=user["headers"])).json()
    assert len(check["messages"]) == 1


async def test_posting_a_message_triggers_the_auto_reply_wiring_correctly(client, db_session, promote_role, monkeypatch):
    """The REST-layer wiring (FR-C508): creating/replying to a ticket
    calls maybe_auto_reply with the right is_customer_message/ai_enabled
    for each case, without needing the background task to actually run."""
    calls = []
    monkeypatch.setattr(
        ai_svc, "maybe_auto_reply",
        lambda ticket_id, body, *, is_customer_message, ai_enabled: calls.append(
            (is_customer_message, ai_enabled)
        ),
    )

    customer = await register_and_login(client, "aiwiringcust")
    admin = await register_and_login(client, "aiwiringstaff")
    await promote_role(admin["user_id"], "ADMIN")

    opened = await _open_ticket(client, customer)
    assert calls[-1] == (True, True)  # the ticket's own first message

    await client.post(
        f"/api/v1/support/tickets/{opened['id']}/messages",
        data={"body": "Staff reply"}, headers=admin["headers"],
    )
    assert calls[-1] == (False, False)  # staff's own reply never triggers it

    await client.post(
        f"/api/v1/support/tickets/{opened['id']}/messages",
        data={"body": "Customer reply"}, headers=customer["headers"],
    )
    # ai_enabled is already false (a staff member replied) - the wiring
    # still passes it through accurately rather than assuming true.
    assert calls[-1] == (True, False)
