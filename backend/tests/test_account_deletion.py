"""FR-U01: a customer deletes their own account (Google Play requirement).

Pins what is deleted, what is kept for accounting, that the old session and
password stop working, and the cases that must be refused.
"""
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.security import create_access_token, get_password_hash
from app.models.kyc import KYCSubmission
from app.models.order import Order, OrderStatus, PaymentMethod
from app.models.password_reset import PasswordResetToken
from app.models.push import PushDevice, PushNotification
from app.models.support import SupportMessage, SupportTicket
from app.models.user import User, UserStatus
from app.models.withdrawal import BankAccount, WithdrawalRequest, WithdrawalStatus
from conftest import create_test_product, fund_wallet, register_and_login

pytestmark = pytest.mark.asyncio

CHECK = "/api/v1/auth/me/deletion"
DELETE = "/api/v1/auth/me/delete"
PASSWORD = "TestPass123!"  # conftest.register_and_login's password


async def _user(db_session, user_id: str) -> User:
    res = await db_session.execute(
        select(User).where(User.id == user_id).execution_options(populate_existing=True))
    return res.scalar_one()


async def _order(db_session, user_id: str, status: OrderStatus) -> Order:
    product = await create_test_product(db_session)
    order = Order(order_no=f"DEL-{uuid.uuid4().hex[:10]}", buyer_id=user_id, beneficiary_id=user_id,
                  product_id=product.id, total_amount=product.retail_price,
                  payment_method=PaymentMethod.WALLET, status=status)
    db_session.add(order)
    await db_session.commit()
    return order


async def test_a_fresh_customer_can_delete_and_needs_their_password(client):
    alice = await register_and_login(client, "delcheck")
    res = await client.get(CHECK, headers=alice["headers"])
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["can_delete"] is True and body["blockers"] == []
    assert body["requires_password"] is True
    assert body["confirm_word"] == "DELETE"


async def test_deletion_needs_the_confirm_word_and_the_right_password(client, db_session):
    bob = await register_and_login(client, "delwrong")
    res = await client.post(DELETE, json={"confirm": "yes", "password": PASSWORD}, headers=bob["headers"])
    assert res.status_code == 400
    res = await client.post(DELETE, json={"confirm": "DELETE", "password": "nope-nope"}, headers=bob["headers"])
    assert res.status_code == 400
    res = await client.post(DELETE, json={"confirm": "DELETE"}, headers=bob["headers"])
    assert res.status_code == 400
    user = await _user(db_session, bob["user_id"])
    assert user.deleted_at is None and user.email == bob["email"]


async def test_deletion_scrubs_personal_data_and_keeps_orders(client, db_session):
    carol = await register_and_login(client, "delfull")
    uid = carol["user_id"]
    order = await _order(db_session, uid, OrderStatus.COMPLETED)

    kyc_dir = Path(settings.KYC_UPLOADS_DIR)
    kyc_dir.mkdir(parents=True, exist_ok=True)
    front = kyc_dir / f"test-del-{uuid.uuid4().hex}.jpg"
    front.write_bytes(b"id document")
    db_session.add(KYCSubmission(user_id=uid, nid_number="1234567890", document_front_filename=front.name))
    db_session.add(BankAccount(user_id=uid, bank_name="Test Bank", holder_name="Carol", account_number="000111222"))
    db_session.add(PushDevice(user_id=uid, token=f"fcm-del-{uuid.uuid4().hex}", platform="android"))
    db_session.add(PushNotification(user_id=uid, title="t", body="b", kind="ADMIN"))
    db_session.add(PasswordResetToken(user_id=uid, token_hash=uuid.uuid4().hex,
                                      expires_at=datetime.now(timezone.utc)))
    await db_session.commit()
    res = await client.post("/api/v1/support/tickets", data={"subject": "Help", "body": "my details"},
                            headers=carol["headers"])
    assert res.status_code in (200, 201), res.text
    ticket_id = res.json()["id"]

    res = await client.post(DELETE, json={"confirm": "delete", "password": PASSWORD}, headers=carol["headers"])
    assert res.status_code == 200, res.text
    assert res.json() == {"status": "deleted"}

    user = await _user(db_session, uid)
    assert user.deleted_at is not None
    assert user.status == UserStatus.SUSPENDED
    assert carol["email"] not in user.email and user.email.endswith("@deleted.invalid")
    assert user.username != carol["username"]
    assert user.phone is None and user.full_name is None and user.google_sub is None
    assert user.referral_code is None

    for model in (KYCSubmission, BankAccount, PushDevice, PushNotification, PasswordResetToken):
        rows = (await db_session.execute(select(model).where(model.user_id == uid))).scalars().all()
        assert rows == [], model.__name__
    assert not front.exists()
    assert (await db_session.get(SupportTicket, ticket_id)) is None
    msgs = (await db_session.execute(select(SupportMessage).where(SupportMessage.ticket_id == ticket_id))).scalars().all()
    assert msgs == []
    # Accounting records stay, still linked to the (now anonymous) account.
    kept = (await db_session.execute(select(Order).where(Order.id == order.id)
                                     .execution_options(populate_existing=True))).scalar_one()
    assert kept.buyer_id == uid

    # The old session and the old password are both dead.
    assert (await client.get("/api/v1/auth/me", headers=carol["headers"])).status_code == 401
    res = await client.post("/api/v1/auth/login", json={"email": carol["email"], "password": PASSWORD})
    assert res.status_code in (400, 401), res.text
    # The email is free again: they can come back with a new account.
    res = await client.post("/api/v1/auth/register", json={
        "email": carol["email"], "username": f"back_{uuid.uuid4().hex[:6]}", "password": PASSWORD})
    assert res.status_code == 200, res.text


async def test_money_left_in_the_wallet_blocks_deletion(client, db_session):
    dave = await register_and_login(client, "delmoney")
    await fund_wallet(db_session, dave["user_id"], Decimal("5.0000"))
    res = await client.get(CHECK, headers=dave["headers"])
    assert res.json()["can_delete"] is False
    assert [b["code"] for b in res.json()["blockers"]] == ["WALLET_BALANCE"]
    res = await client.post(DELETE, json={"confirm": "DELETE", "password": PASSWORD}, headers=dave["headers"])
    assert res.status_code == 409
    assert (await _user(db_session, dave["user_id"])).deleted_at is None


async def test_a_pending_withdrawal_or_an_order_in_progress_blocks_deletion(client, db_session):
    erin = await register_and_login(client, "delpending")
    db_session.add(WithdrawalRequest(reference_no=f"WD-{uuid.uuid4().hex[:10]}", user_id=erin["user_id"],
                                     amount=Decimal("10"), fee_amount=Decimal("0"), net_amount=Decimal("10"),
                                     account_snapshot={}, status=WithdrawalStatus.PENDING))
    await db_session.commit()
    await _order(db_session, erin["user_id"], OrderStatus.PROCESSING)
    codes = {b["code"] for b in (await client.get(CHECK, headers=erin["headers"])).json()["blockers"]}
    assert codes == {"PENDING_WITHDRAWAL", "ORDER_IN_PROGRESS"}
    res = await client.post(DELETE, json={"confirm": "DELETE", "password": PASSWORD}, headers=erin["headers"])
    assert res.status_code == 409


async def test_business_accounts_are_closed_by_support(client, db_session, promote_role):
    frank = await register_and_login(client, "delmerchant")
    await promote_role(frank["user_id"], "MERCHANT")
    codes = [b["code"] for b in (await client.get(CHECK, headers=frank["headers"])).json()["blockers"]]
    assert codes == ["BUSINESS_ACCOUNT"]
    res = await client.post(DELETE, json={"confirm": "DELETE", "password": PASSWORD}, headers=frank["headers"])
    assert res.status_code == 409


async def test_a_google_account_confirms_with_the_word_alone(client, db_session):
    suffix = uuid.uuid4().hex[:8]
    user = User(email=f"g_{suffix}@example.com", username=f"g_{suffix}", google_sub=f"sub-{suffix}",
                hashed_password=get_password_hash(uuid.uuid4().hex), status=UserStatus.ACTIVE)
    db_session.add(user)
    await db_session.commit()
    headers = {"Authorization": f"Bearer {create_access_token(user.id, 'USER')}"}
    assert (await client.get(CHECK, headers=headers)).json()["requires_password"] is False
    res = await client.post(DELETE, json={"confirm": "DELETE"}, headers=headers)
    assert res.status_code == 200, res.text
    deleted = await _user(db_session, user.id)
    assert deleted.google_sub is None and deleted.deleted_at is not None
