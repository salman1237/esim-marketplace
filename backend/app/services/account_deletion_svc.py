"""FR-U01: a customer deletes their own account (Google Play requires apps that
create accounts to offer this, in the app and on the web).

The users row is kept: orders, payments, withdrawals and referral rewards
reference it and are accounting records that must be retained. Everything
else that identifies the person is deleted or blanked, and the account is
disabled (status SUSPENDED, which every sign-in path rejects, plus
deleted_at).

Deleted: KYC submission and its ID-document files, saved bank / mobile-wallet
payout accounts, push devices and the notification inbox, support tickets and
their messages, password-reset tokens.
Blanked on the user: email, username, name, phone, avatar, Google link,
referral code, password.
Kept: orders and eSIM records, payments, withdrawal history, referral and
discount records, ledger and wallet rows (the withdrawable wallet must be
empty first; promo credit is forfeited).
"""
from __future__ import annotations

import secrets
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.core.security import get_password_hash
from app.models.agent import AgentProfile
from app.models.kyc import KYCSubmission
from app.models.merchant import MerchantProfile
from app.models.order import Order, OrderStatus
from app.models.password_reset import PasswordResetToken
from app.models.push import PushDevice, PushNotification
from app.models.support import SupportTicket
from app.models.user import User, UserRole, UserStatus
from app.models.wallet import Wallet, WalletType
from app.models.withdrawal import BankAccount, WithdrawalRequest, WithdrawalStatus

logger = get_logger(__name__)

CONFIRM_WORD = "DELETE"

# Orders where money has been taken and the eSIM isn't settled yet. Deleting
# now would orphan an eSIM the customer paid for.
_IN_FLIGHT = (OrderStatus.PAID, OrderStatus.PROCESSING)


def requires_password(user: User) -> bool:
    """Accounts that signed up with Google never chose a password (theirs is
    random), so for them typing the confirmation word is the re-check."""
    return not user.google_sub


async def blockers(db: AsyncSession, user: User) -> list[dict]:
    """Reasons this account can't be deleted yet, each {code, message}."""
    out: list[dict] = []
    if user.role != UserRole.USER:
        out.append({"code": "BUSINESS_ACCOUNT",
                    "message": "Staff, merchant and agent accounts are closed by our support team. Please contact support."})
    else:
        merchant = await db.scalar(select(MerchantProfile.id).where(MerchantProfile.user_id == user.id))
        agent = await db.scalar(select(AgentProfile.id).where(AgentProfile.user_id == user.id))
        if merchant or agent:
            out.append({"code": "BUSINESS_ACCOUNT",
                        "message": "This account has a merchant or agent application. Please contact support to close it."})

    balance = await db.scalar(select(Wallet.balance).where(
        Wallet.user_id == user.id, Wallet.wallet_type == WalletType.DEFAULT))
    if balance is not None and Decimal(balance) > 0:
        out.append({"code": "WALLET_BALANCE",
                    "message": "Your wallet still has money in it. Withdraw it or spend it on eSIMs first."})

    pending_withdrawal = await db.scalar(select(WithdrawalRequest.id).where(
        WithdrawalRequest.user_id == user.id, WithdrawalRequest.status == WithdrawalStatus.PENDING).limit(1))
    if pending_withdrawal:
        out.append({"code": "PENDING_WITHDRAWAL",
                    "message": "You have a withdrawal waiting to be paid. You can delete your account once it's done."})

    in_flight = await db.scalar(select(Order.id).where(
        Order.buyer_id == user.id, Order.status.in_(_IN_FLIGHT)).limit(1))
    if in_flight:
        out.append({"code": "ORDER_IN_PROGRESS",
                    "message": "An order is still being prepared. You can delete your account once it's finished."})
    return out


def _kyc_files(sub: KYCSubmission) -> list[Path]:
    base = Path(settings.KYC_UPLOADS_DIR)
    names = [sub.document_front_filename, sub.document_back_filename]
    return [base / n for n in names if n]


async def delete_account(db: AsyncSession, user: User) -> None:
    """Scrubs and disables `user`. Caller has already checked blockers() and
    re-authenticated; this commits."""
    files: list[Path] = []
    kyc = (await db.execute(select(KYCSubmission).where(KYCSubmission.user_id == user.id))).scalars().all()
    for sub in kyc:
        files.extend(_kyc_files(sub))

    for model in (KYCSubmission, BankAccount, PushDevice, PushNotification, PasswordResetToken):
        await db.execute(delete(model).where(model.user_id == user.id))
    # Messages go with their ticket (ON DELETE CASCADE).
    await db.execute(delete(SupportTicket).where(SupportTicket.user_id == user.id))

    tag = user.id
    user.email = f"deleted-{tag}@deleted.invalid"
    user.username = f"deleted-{tag}"
    user.full_name = None
    user.phone = None
    user.avatar_url = None
    user.google_sub = None
    user.referral_code = None
    user.email_verified = False
    user.is_kyc_verified = False
    user.hashed_password = get_password_hash(secrets.token_urlsafe(32))
    user.status = UserStatus.SUSPENDED
    user.deleted_at = datetime.utcnow()
    await db.commit()

    # Files last: if the commit failed, the documents still match a live row.
    for path in files:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:  # pragma: no cover - disk trouble shouldn't undo a deletion
            logger.warning("kyc_file_delete_failed", user_id=tag, file=path.name, error=str(exc))
    logger.info("account_deleted", user_id=tag)
