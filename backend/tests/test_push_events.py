"""FR-N04: the customer's own events become push notifications - but only
once the change they report is committed, once per event, and never for a
support reply the customer is already watching live.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.models.push import PushNotification
from app.services import checkout_svc, push_events, push_svc
from app.services.ws_manager import manager
from conftest import register_and_login
from test_esimaccess_checkout import _esimaccess_product, _order_for
from test_support import _open_ticket, _staff
from test_withdrawals import _admin as _wd_admin, _ready_user

pytestmark = pytest.mark.asyncio


@pytest.fixture
def sent(monkeypatch):
    """What would be dispatched after each commit, instead of sending it."""
    items: list[dict] = []
    monkeypatch.setattr(push_events, "_dispatch", items.append)
    return items


def _fake_session():
    return SimpleNamespace(sync_session=SimpleNamespace(info={}))


# --- the commit gate ---------------------------------------------------------

async def test_nothing_goes_out_until_the_change_commits(client, db_session, sent):
    user = await register_and_login(client, "pushgate")
    push_events.queue(db_session, user_id=user["user_id"], kind="WALLET_CREDIT", title="t", body="b")
    assert sent == []
    await db_session.commit()
    assert [i["user_id"] for i in sent] == [user["user_id"]]


async def test_a_rolled_back_change_sends_nothing(client, db_session, sent):
    user = await register_and_login(client, "pushrollback")
    await db_session.execute(select(PushNotification.id).limit(1))  # a transaction is open
    push_events.queue(db_session, user_id=user["user_id"], kind="ORDER_REFUNDED", title="t", body="b")
    await db_session.rollback()
    await db_session.commit()
    assert sent == []


async def test_coalesced_events_in_one_transaction_send_once(client, db_session, sent):
    user = await register_and_login(client, "pushcoalesce")
    for _ in range(3):
        push_events.queue(db_session, user_id=user["user_id"], kind="SUPPORT_REPLY",
                          title="t", body="b", coalesce_key="support-1")
    await db_session.commit()
    assert len(sent) == 1


async def test_no_account_means_nothing_to_send():
    db = _fake_session()
    push_events.queue(db, user_id=None, kind="SUPPORT_REPLY", title="t", body="b")
    assert db.sync_session.info == {}


# --- delivery ----------------------------------------------------------------

async def test_delivery_lands_in_the_inbox_once_per_dedupe_key(client, db_session):
    user = await register_and_login(client, "pushdeliver")
    item = {
        "user_id": user["user_id"], "kind": "ESIM_READY", "title": "Your eSIM is ready",
        "body": "Ready.", "data": {"type": "esim", "esim_id": "x"}, "dedupe_key": f"esim-ready-{user['user_id']}",
        "esim_profile_id": None, "_coalesce": None, "_unless_watching_ticket": None,
    }
    with patch.object(push_svc, "service_account", return_value=None):
        await push_events._send(item)
        await push_events._send(item)  # a second path reporting the same event
    rows = (await db_session.execute(
        select(PushNotification).where(PushNotification.user_id == user["user_id"])
    )).scalars().all()
    assert [r.kind for r in rows] == ["ESIM_READY"]


async def test_a_reply_the_customer_is_watching_is_not_pushed(client, db_session):
    user = await register_and_login(client, "pushwatching")
    item = {
        "user_id": user["user_id"], "kind": "SUPPORT_REPLY", "title": "t", "body": "b", "data": {},
        "dedupe_key": None, "esim_profile_id": None, "_coalesce": None,
        "_unless_watching_ticket": "ticket-watched",
    }
    customer_socket, staff_socket = object(), object()
    manager.connect_ticket("ticket-watched", staff_socket, staff=True)
    try:
        # Only staff on the channel: the customer still gets the push.
        assert manager.customer_watching("ticket-watched") is False
        manager.connect_ticket("ticket-watched", customer_socket)
        assert manager.customer_watching("ticket-watched") is True
        with patch.object(push_svc, "service_account", return_value=None):
            await push_events._send(item)
    finally:
        manager.disconnect_ticket("ticket-watched", customer_socket)
        manager.disconnect_ticket("ticket-watched", staff_socket)
    assert manager.customer_watching("ticket-watched") is False
    rows = (await db_session.execute(
        select(PushNotification).where(PushNotification.user_id == user["user_id"])
    )).scalars().all()
    assert rows == []


# --- the events, through the real code paths ---------------------------------

async def test_a_staff_reply_notifies_the_customer_but_their_own_message_does_not(
        client, db_session, promote_role, sent):
    user = await register_and_login(client, "pushsupport")
    ticket = await _open_ticket(client, user)
    sent.clear()  # opening the ticket is the customer speaking

    await client.post(f"/api/v1/support/tickets/{ticket['id']}/messages",
                      data={"body": "More detail from me."}, headers=user["headers"])
    assert sent == []

    admin = await _staff(client, promote_role, "pushsupportadmin")
    res = await client.post(f"/api/v1/support/tickets/{ticket['id']}/messages",
                            data={"body": "Please restart your phone and try again."},
                            headers=admin["headers"])
    assert res.status_code == 200, res.text
    assert len(sent) == 1
    item = sent[0]
    assert item["user_id"] == user["user_id"]
    assert item["kind"] == "SUPPORT_REPLY"
    assert item["title"] == "Triptel Support replied"
    assert item["body"] == "Please restart your phone and try again."
    assert item["data"] == {"type": "support", "ticket_id": ticket["id"]}
    assert item["_unless_watching_ticket"] == ticket["id"]


async def test_a_delivered_esim_notifies_its_owner(client, db_session, mock_esimaccess, sent):
    from app.services.order_fulfilment import fulfil_order

    user = await register_and_login(client, "pushready")
    product = await _esimaccess_product(db_session)
    order = await _order_for(db_session, product, user["user_id"])
    sent.clear()

    await fulfil_order(order.id)

    ready = [i for i in sent if i["kind"] == "ESIM_READY"]
    assert len(ready) == 1
    assert ready[0]["user_id"] == user["user_id"]
    assert ready[0]["data"]["type"] == "esim" and ready[0]["data"]["esim_id"]
    assert ready[0]["dedupe_key"] == f"esim-ready-{order.id}"
    assert product.title_en in ready[0]["body"]


async def test_a_failed_order_tells_the_buyer_it_was_refunded(client, db_session, mock_esimaccess, sent):
    from app.services.esimaccess_adapter import ESIMAccessError

    mock_esimaccess.create_order.side_effect = ESIMAccessError("business error: insufficient balance")
    user = await register_and_login(client, "pushrefund")
    product = await _esimaccess_product(db_session)
    order = await _order_for(db_session, product, user["user_id"])
    sent.clear()

    await checkout_svc.provision_esim(db_session, order, product, user["user_id"], user["user_id"], "USER")
    assert sent == []  # not committed yet
    await db_session.commit()

    assert [i["kind"] for i in sent] == ["ORDER_REFUNDED"]
    assert sent[0]["title"] == "Order refunded"
    assert order.order_no in sent[0]["body"]
    assert sent[0]["data"]["type"] == "wallet"


async def test_a_rejected_withdrawal_says_why(client, db_session, promote_role, sent):
    user = await _ready_user(client, db_session)
    created = await client.post(
        "/api/v1/withdrawals", json={"amount": "30", "bank_account_id": user["account_id"]}, headers=user["headers"]
    )
    admin = await _wd_admin(client, promote_role)
    sent.clear()
    res = await client.post(
        f"/api/v1/admin/withdrawals/{created.json()['id']}/reject?reason=Name+mismatch", headers=admin["headers"]
    )
    assert res.status_code == 200, res.text

    assert [i["kind"] for i in sent] == ["WITHDRAWAL"]
    assert sent[0]["user_id"] == user["user_id"]
    assert sent[0]["title"] == "Withdrawal rejected"
    assert "Name mismatch" in sent[0]["body"]


async def test_event_texts_and_routing_data():
    db = _fake_session()
    push_events.support_reply(db, ticket=SimpleNamespace(id="t1", user_id="u1"),
                              body="(attachment only)", is_ai=True)
    push_events.support_reply(db, ticket=SimpleNamespace(id="t2", user_id=None), body="hi", is_ai=False)
    push_events.wallet_credited(db, user_id="u1", ref="sp-1", manual=False)
    push_events.withdrawal_decided(db, user_id="u1", request_id="w1", reference_no="WD-1", paid=True)
    push_events.esim_topup_done(db, user_id="u1", topup_id="tp1", profile_id="p1", title="Japan 1GB", ok=True)
    pending = db.sync_session.info[push_events.PENDING_KEY]

    reply, credit, paid, topup = pending  # the guest ticket queued nothing
    assert (reply["title"], reply["body"]) == ("Triptel AI replied", "Sent an attachment.")
    assert credit["dedupe_key"] == "wallet-credit-sp-1"
    assert (paid["title"], paid["data"]) == ("Withdrawal paid", {"type": "withdrawal", "withdrawal_id": "w1"})
    assert (topup["title"], topup["data"]) == ("Data added", {"type": "esim", "esim_id": "p1"})
    assert len(push_events.short("x" * 500)) == push_events.BODY_MAX


async def test_the_real_dispatch_after_commit_reaches_the_inbox(client, db_session):
    """No capture: a real commit hands the event to a real background task."""
    import asyncio

    user = await register_and_login(client, "pushrealdispatch")
    await db_session.execute(select(PushNotification.id).limit(1))
    push_events.wallet_credited(db_session, user_id=user["user_id"], ref=f"real-{user['user_id']}", manual=False)
    with patch.object(push_svc, "service_account", return_value=None):
        await db_session.commit()
        assert push_events._tasks, "the commit should have started a send task"
        await asyncio.gather(*list(push_events._tasks))
    rows = (await db_session.execute(
        select(PushNotification).where(PushNotification.user_id == user["user_id"])
    )).scalars().all()
    assert [(r.kind, r.title) for r in rows] == [("WALLET_CREDIT", "Wallet topped up")]
