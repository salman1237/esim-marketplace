import asyncio
import csv
import io
import re
import uuid
import secrets
import hashlib
from decimal import Decimal
from pathlib import Path
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, File, Form
from fastapi.responses import FileResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_
from sqlalchemy.orm import aliased
from app.core.config import settings
from app.core.database import get_db, AsyncSessionLocal
from app.core.timeutil import bd_datestamp
from app.core.deps import require_admin, require_super_admin
from app.core.security import get_password_hash
from app.models.user import User, UserRole, UserStatus
from app.models.merchant import MerchantProfile, MerchantStatus
from app.models.wallet import Wallet, WalletType, LedgerRefType
from app.models.order import Order, ESIMProfile, ESIMStatus, OrderStatus, PaymentMethod
from app.models.catalog import Country, Product
from app.models.payment import ManualPaymentRequest, ManualPaymentStatus
from app.models.settings import PlatformSetting, CurrencyRate, Language, Translation
from app.models.audit import AuditLog, SupplierTransactionLog
from app.models.kyc import KYCSubmission, KYCStatus
from app.models.commission_tier import CommissionTier
from app.models.partner_api import ApiKey
from app.models.withdrawal import WithdrawalRequest, WithdrawalStatus
from app.models.discount import DiscountCode, DiscountRedemption, DiscountScope, DiscountType
from app.models.referral import ReferralEvent, ReferralReward, ReferralRewardStatus
from app.models.agent import AgentProfile, AgentStatus
from app.models.agent_bonus import AgentBonusRequest, AgentBonusStatus
from app.models.faq import FaqArticle
from app.models.esim_telemetry import ESIMTelemetry
from datetime import date as Date, datetime, timedelta, timezone
from app.core.seed_translations import EN_TRANSLATIONS, flatten
from app.schemas.settings import (
    UpdateBrandingRequest, CurrencyOverrideRequest, LanguageToggleRequest,
    LanguageCreateRequest, TranslationUpsertRequest, UpdatePaymentMethodsRequest, UpdateLegalDocumentRequest,
)
from app.services import push_events
from app.services.ledger_svc import LedgerService
from app.services import image_svc
from app.services.payment_methods_svc import get_payment_methods, set_payment_methods
from app.services.legal_content_svc import LEGAL_TITLES, get_legal_document, save_legal_document
from app.services import (
    ai_config_svc, ai_svc, agent_svc, discount_svc, esim_telemetry_svc, gateway_config_svc, notify_svc,
    referral_settings_svc, referral_svc, topup_limits_svc, withdrawal_settings_svc, withdrawal_svc,
)
from app.services.admin_overview_svc import build_overview
from app.services.catalog_export_svc import build_catalog_workbook
from app.services import report_export_svc
from app.services.esim_search_svc import esim_counts, search_esims
from app.services.wallet_report_svc import build_wallet_report
from app.services.unused_esim_report_svc import (
    build_unused_esim_report,
    get_test_identifiers,
    set_test_identifiers,
)
from app.services.shurjopay_svc import ShurjoPayService
from app.services.pricing_svc import MAX_SELLING_PROFIT_PCT, get_selling_profit_pct, retail_price_for, set_selling_profit_pct
from app.services.audit_svc import AuditService
from app.services.catalog_sync_svc import sync_vivape_catalog, sync_esimaccess_catalog
from app.services.supplier_settings_svc import any_vivape_supplier_enabled, get_enabled_suppliers, serialize_all, set_enabled_suppliers, supplier_visible_filter
from app.services.vivape_adapter import VivaPeAdapter
from app.services.esimaccess_adapter import ESIMAccessAdapter, ESIMAccessError
from app.services.currency_svc import CurrencyService
from app.services.checkout_svc import provision_esim, refund_cancelled_esim
from app.services.email_svc import EmailService


from pydantic import BaseModel, Field, EmailStr, field_validator
from typing import Optional
from app.core.logging import get_logger

logger = get_logger(__name__)


class ProductUpdateRequest(BaseModel):
    retail_price: Optional[float] = None
    is_active: Optional[bool] = None
    is_featured: Optional[bool] = None
    # Picks the product GET /catalog/featured returns for the storefront's
    # "Global" search-sheet card - see Product.is_storefront_highlight.
    is_storefront_highlight: Optional[bool] = None

class UserRoleUpdateRequest(BaseModel):
    role: UserRole

class UserStatusUpdateRequest(BaseModel):
    is_active: bool

class MerchantCommissionUpdateRequest(BaseModel):
    rate_pct: Decimal = Field(..., ge=0, le=100)

class CommissionTierCreateRequest(BaseModel):
    min_volume_usd: Decimal = Field(..., ge=0)
    rate_pct: Decimal = Field(..., ge=0, le=100)

class StaffAccountCreateRequest(BaseModel):
    email: EmailStr
    username: str
    password: str
    role: UserRole
    full_name: Optional[str] = None

router = APIRouter(prefix="/admin", tags=["Admin & Super Admin"])

# --- Overview & Analytics ---
@router.get("/stats", dependencies=[Depends(require_admin)])
async def get_admin_stats(db: AsyncSession = Depends(get_db)):
    users_count = await db.scalar(select(func.count(User.id)))
    # Successful sales only. An order row exists from the moment checkout
    # opens the payment page, so counting every row put abandoned ShurjoPay
    # checkouts in the revenue: on 2026-12-18 the card read ৳1754.04 when
    # not one taka had been paid. COMPLETED = paid and the eSIM delivered;
    # a failed or cancelled order was refunded and is no revenue either.
    completed = Order.status == OrderStatus.COMPLETED
    orders_count = await db.scalar(select(func.count(Order.id)).where(completed))
    revenue = await db.scalar(select(func.sum(Order.total_amount)).where(completed))
    esims_count = await db.scalar(select(func.count(ESIMProfile.id)))

    return {
        "total_users": users_count or 0,
        "total_orders": orders_count or 0,
        "total_revenue": float(revenue or 0),
        "currency": settings.BASE_CURRENCY,
        "total_esims_issued": esims_count or 0
    }

# --- Catalog Sync & Pricing ---
@router.post("/catalog/sync", dependencies=[Depends(require_admin)])
async def sync_catalog_from_vivape(db: AsyncSession = Depends(get_db)):
    return await sync_vivape_catalog(db)

@router.post("/catalog/sync-esimaccess", dependencies=[Depends(require_admin)])
async def sync_catalog_from_esimaccess(db: AsyncSession = Depends(get_db)):
    return await sync_esimaccess_catalog(db)

# --- Merchant Approval Queue ---
@router.get("/merchants/queue", dependencies=[Depends(require_admin)])
async def get_merchant_queue(db: AsyncSession = Depends(get_db)):
    """Includes each partner's agent, so the Merchants tab can show who earns
    on their sales and change it."""
    agent_user = aliased(User)
    res = await db.execute(
        select(MerchantProfile, User, agent_user.username, AgentProfile.agent_code, AgentProfile.commission_rate_pct)
        .join(User, MerchantProfile.user_id == User.id)
        .outerjoin(agent_user, MerchantProfile.agent_id == agent_user.id)
        .outerjoin(AgentProfile, AgentProfile.user_id == MerchantProfile.agent_id)
    )
    return [
        {
            "id": m.id,
            "user_id": u.id,
            "username": u.username,
            "email": u.email,
            "business_name": m.business_name,
            "trade_license": m.trade_license,
            "contact_phone": m.contact_phone,
            "status": m.status.value,
            "commission_rate_pct": float(m.commission_rate_pct),
            "agent": {
                "user_id": m.agent_id,
                "username": agent_username,
                "agent_code": agent_code,
                "commission_rate_pct": float(agent_rate) if agent_rate is not None else None,
            } if m.agent_id else None,
            "created_at": m.created_at
        }
        for m, u, agent_username, agent_code, agent_rate in res.all()
    ]

@router.put("/merchants/{merchant_id}/commission", dependencies=[Depends(require_super_admin)])
async def update_merchant_commission(
    merchant_id: str,
    req: MerchantCommissionUpdateRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(MerchantProfile).where(MerchantProfile.id == merchant_id))
    m = res.scalar_one_or_none()
    if not m:
        raise HTTPException(status_code=404, detail="Merchant not found")

    before_rate = float(m.commission_rate_pct)
    m.commission_rate_pct = req.rate_pct

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_MERCHANT_COMMISSION",
        before_state={"merchant_id": m.id, "commission_rate_pct": before_rate},
        after_state={"merchant_id": m.id, "commission_rate_pct": float(req.rate_pct)},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "commission_rate_pct": float(req.rate_pct)}


# --- Partner Reseller API Keys ---
@router.get("/merchants/{merchant_id}/api-key", dependencies=[Depends(require_admin)])
async def get_partner_api_key_status(merchant_id: str, db: AsyncSession = Depends(get_db)):
    res = await db.execute(
        select(ApiKey).where(ApiKey.merchant_id == merchant_id, ApiKey.is_active == True)
    )
    key = res.scalar_one_or_none()
    if not key:
        return {"has_active_key": False}
    return {
        "has_active_key": True,
        "key_prefix": key.key_prefix,
        "created_at": key.created_at,
        "last_used_at": key.last_used_at,
    }

@router.post("/merchants/{merchant_id}/api-key", dependencies=[Depends(require_super_admin)])
async def generate_partner_api_key(
    merchant_id: str,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(MerchantProfile).where(MerchantProfile.id == merchant_id))
    m = res.scalar_one_or_none()
    if not m:
        raise HTTPException(status_code=404, detail="Merchant not found")
    if m.status != MerchantStatus.APPROVED:
        raise HTTPException(status_code=400, detail="Merchant must be approved before issuing a Partner API key")

    # One active key per merchant for v1 - generating a new one retires
    # any existing key rather than allowing several live at once.
    existing_res = await db.execute(
        select(ApiKey).where(ApiKey.merchant_id == merchant_id, ApiKey.is_active == True)
    )
    for existing in existing_res.scalars().all():
        existing.is_active = False
        existing.revoked_at = datetime.now(timezone.utc)

    raw_key = f"esim_live_{secrets.token_hex(16)}"
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    new_key = ApiKey(merchant_id=merchant_id, key_prefix=raw_key[:16], key_hash=key_hash)
    db.add(new_key)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="GENERATE_PARTNER_API_KEY",
        after_state={"merchant_id": merchant_id, "key_prefix": new_key.key_prefix},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {
        "status": "success",
        "api_key": raw_key,
        "key_prefix": new_key.key_prefix,
        "warning": "This is the only time the full key is shown - store it securely.",
    }

@router.delete("/merchants/{merchant_id}/api-key", dependencies=[Depends(require_super_admin)])
async def revoke_partner_api_key(
    merchant_id: str,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(
        select(ApiKey).where(ApiKey.merchant_id == merchant_id, ApiKey.is_active == True)
    )
    keys = res.scalars().all()
    if not keys:
        raise HTTPException(status_code=404, detail="No active API key for this merchant")
    for k in keys:
        k.is_active = False
        k.revoked_at = datetime.now(timezone.utc)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="REVOKE_PARTNER_API_KEY", before_state={"merchant_id": merchant_id},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success"}


# --- Commission Tiers (global, volume-based - see
# checkout_svc.get_effective_commission_rate for how these apply) ---
@router.get("/commission-tiers", dependencies=[Depends(require_admin)])
async def list_commission_tiers(db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(CommissionTier).order_by(CommissionTier.min_volume_usd.asc()))
    return [
        {"id": t.id, "min_volume_usd": float(t.min_volume_usd), "rate_pct": float(t.rate_pct)}
        for t in res.scalars().all()
    ]

@router.post("/commission-tiers", dependencies=[Depends(require_super_admin)])
async def create_commission_tier(
    req: CommissionTierCreateRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    existing = await db.execute(select(CommissionTier).where(CommissionTier.min_volume_usd == req.min_volume_usd))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="A tier already exists at that volume threshold")

    tier = CommissionTier(min_volume_usd=req.min_volume_usd, rate_pct=req.rate_pct)
    db.add(tier)
    await db.flush()

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="CREATE_COMMISSION_TIER",
        after_state={"min_volume_usd": float(req.min_volume_usd), "rate_pct": float(req.rate_pct)},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"id": tier.id, "min_volume_usd": float(tier.min_volume_usd), "rate_pct": float(tier.rate_pct)}

@router.delete("/commission-tiers/{tier_id}", dependencies=[Depends(require_super_admin)])
async def delete_commission_tier(
    tier_id: str,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(CommissionTier).where(CommissionTier.id == tier_id))
    tier = res.scalar_one_or_none()
    if not tier:
        raise HTTPException(status_code=404, detail="Tier not found")

    before = {"min_volume_usd": float(tier.min_volume_usd), "rate_pct": float(tier.rate_pct)}
    await db.delete(tier)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="DELETE_COMMISSION_TIER", before_state=before,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success"}


@router.post("/merchants/{merchant_id}/approve", dependencies=[Depends(require_admin)])
async def approve_merchant(
    merchant_id: str,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(MerchantProfile).where(MerchantProfile.id == merchant_id))
    m = res.scalar_one_or_none()
    if not m:
        raise HTTPException(status_code=404, detail="Merchant application not found")
    if m.status != MerchantStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"Application already {m.status.value.lower()}")

    m.status = MerchantStatus.APPROVED
    m.reviewed_by_id = admin_user.id

    # Upgrade user role
    u_res = await db.execute(select(User).where(User.id == m.user_id))
    user = u_res.scalar_one_or_none()
    if user:
        user.role = UserRole.MERCHANT
        await LedgerService.ensure_wallets_for_user(db, user.id, UserRole.MERCHANT)
        # Whoever referred this account earns the new-partner reward, if the
        # admin configured one. Never fails the approval.
        try:
            reward = await referral_svc.grant(db, user, ReferralEvent.NEW_MERCHANT)
            if reward:
                referrer = (await db.execute(
                    select(User).where(User.id == reward.referrer_id)
                )).scalar_one_or_none()
                if referrer:
                    notify_svc.referred_became_merchant(
                        to=referrer.email, referrer=referrer.username,
                        business_name=m.business_name,
                        reward=str(reward.referrer_amount), currency=settings.BASE_CURRENCY,
                    )
        except Exception as e:
            logger.warning("referral_new_merchant_grant_failed", user_id=user.id, error=str(e))

        notify_svc.merchant_approved(
            to=user.email, business_name=m.business_name,
            rate_pct=str(m.commission_rate_pct), username=user.username,
        )

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="APPROVE_MERCHANT", after_state={"merchant_id": m.id, "business": m.business_name},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "message": "Merchant approved"}


@router.post("/merchants/{merchant_id}/reject", dependencies=[Depends(require_admin)])
async def reject_merchant(
    merchant_id: str,
    request: Request,
    reason: Optional[str] = None,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(MerchantProfile).where(MerchantProfile.id == merchant_id))
    m = res.scalar_one_or_none()
    if not m:
        raise HTTPException(status_code=404, detail="Merchant application not found")
    if m.status != MerchantStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"Application already {m.status.value.lower()}")

    m.status = MerchantStatus.REJECTED
    m.reviewed_by_id = admin_user.id
    m.rejection_reason = reason

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="REJECT_MERCHANT", after_state={"merchant_id": m.id, "reason": reason},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "message": "Merchant application rejected"}

# --- Manual Payments Queue ---
@router.get("/payments/manual-queue", dependencies=[Depends(require_admin)])
async def get_manual_payments(db: AsyncSession = Depends(get_db)):
    res = await db.execute(
        select(ManualPaymentRequest, User).join(User, ManualPaymentRequest.user_id == User.id)
        .order_by(ManualPaymentRequest.created_at.desc())
    )
    return [
        {
            "id": p.id,
            "username": u.username,
            "email": u.email,
            "amount": float(p.amount),
            "currency": p.currency,
            "bank_name": p.bank_name,
            "transaction_id": p.transaction_id,
            "receipt_url": p.receipt_url,
            "status": p.status.value,
            "created_at": p.created_at
        }
        for p, u in res.all()
    ]

@router.post("/payments/manual/{request_id}/approve", dependencies=[Depends(require_admin)])
async def approve_manual_payment(
    request_id: str,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(ManualPaymentRequest).where(ManualPaymentRequest.id == request_id))
    p = res.scalar_one_or_none()
    if not p:
        raise HTTPException(status_code=404, detail="Payment request not found")
    if p.status != ManualPaymentStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"Request already {p.status.value.lower()}")

    p.status = ManualPaymentStatus.APPROVED
    p.reviewed_by_id = admin_user.id

    # Credit Default Wallet
    w_res = await db.execute(
        select(Wallet).where(Wallet.user_id == p.user_id, Wallet.wallet_type == WalletType.DEFAULT)
    )
    wallet = w_res.scalar_one_or_none()
    if wallet:
        # Convert the deposited currency (usually BDT) into the base currency.
        rate = await CurrencyService.get_effective_rate(db, p.currency)
        amount_base = (Decimal(str(p.amount)) / rate).quantize(Decimal("0.0001"))
        await LedgerService.credit(
            db, wallet.id, amount_base,
            LedgerRefType.DEPOSIT_MANUAL,
            ref_id=p.id,
            description=f"Manual Deposit Approved ({p.amount} {p.currency})",
            idempotency_key=f"manual-payment-{p.id}"
        )
        push_events.wallet_credited(db, user_id=p.user_id, ref=f"manual-payment-{p.id}", manual=True)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="APPROVE_MANUAL_PAYMENT", after_state={"payment_id": p.id, "amount": float(p.amount)},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "message": "Payment approved and wallet credited"}


@router.post("/payments/manual/{request_id}/reject", dependencies=[Depends(require_admin)])
async def reject_manual_payment(
    request_id: str,
    request: Request,
    reason: Optional[str] = None,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(ManualPaymentRequest).where(ManualPaymentRequest.id == request_id))
    p = res.scalar_one_or_none()
    if not p:
        raise HTTPException(status_code=404, detail="Payment request not found")
    if p.status != ManualPaymentStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"Request already {p.status.value.lower()}")

    p.status = ManualPaymentStatus.REJECTED
    p.reviewed_by_id = admin_user.id
    p.admin_notes = reason
    push_events.deposit_rejected(db, user_id=p.user_id, payment_id=p.id, reason=reason)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="REJECT_MANUAL_PAYMENT", after_state={"payment_id": p.id, "reason": reason},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "message": "Payment request rejected"}


# --- Customer Wallet & Order Actions (Admin console "Customer Wallet" tab) ---
# Available to both Admin and Super Admin, matching the manual-deposit
# approval gate above - the admin action here *is* the approval, there's
# no separate review step. A narrower search endpoint than GET /users
# (which is Super-Admin-only, since it also exposes role editing) so a
# plain Admin can find a customer without gaining that broader access.

@router.get("/customers/search", dependencies=[Depends(require_admin)])
async def search_customers(q: str = Query(..., min_length=2), db: AsyncSession = Depends(get_db)):
    res = await db.execute(
        select(User).where(
            (User.username.ilike(f"%{q}%")) | (User.email.ilike(f"%{q}%"))
        ).limit(10)
    )
    users = res.scalars().all()
    results = []
    for u in users:
        w_res = await db.execute(
            select(Wallet).where(Wallet.user_id == u.id, Wallet.wallet_type == WalletType.DEFAULT)
        )
        wallet = w_res.scalar_one_or_none()
        results.append({
            "id": u.id,
            "username": u.username,
            "email": u.email,
            "role": u.role.value,
            "wallet_balance": float(wallet.balance) if wallet else 0.0,
        })
    return results


class RechargeWalletRequest(BaseModel):
    amount: Decimal = Field(..., gt=0)
    description: Optional[str] = None



class DeductWalletRequest(BaseModel):
    amount: Decimal = Field(..., gt=0)
    description: Optional[str] = None
    # A deduction and a refund are the same movement of money in opposite
    # directions, but they are NOT the same event to an accountant or to a
    # customer reading their ledger, so the reason is recorded rather than
    # inferred.
    reason: str = "ADJUSTMENT"


@router.get("/customers/{user_id}/wallet", dependencies=[Depends(require_admin)])
async def get_customer_wallet(user_id: str, db: AsyncSession = Depends(get_db)):
    """Current balances before an admin moves anything - adjusting a
    balance you cannot see is how the wrong account gets debited."""
    res = await db.execute(select(Wallet, User).join(User, Wallet.user_id == User.id).where(Wallet.user_id == user_id))
    rows = res.all()
    if not rows:
        raise HTTPException(status_code=404, detail="Customer wallet not found")
    user = rows[0][1]
    return {
        "user_id": user_id,
        "username": user.username,
        "email": user.email,
        "wallets": [
            {"wallet_type": w.wallet_type.value, "balance": float(w.balance), "currency": settings.BASE_CURRENCY}
            for w, _ in rows
        ],
    }


@router.post("/customers/{user_id}/wallet/deduct", dependencies=[Depends(require_super_admin)])
async def deduct_customer_wallet(
    user_id: str,
    req: DeductWalletRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    """Takes money out of a customer wallet. Super-admin only: adding
    balance can be undone by deducting it, but deducting someone else's
    money is the half that can leave a customer unable to buy what they
    already paid for, so it sits behind the stricter gate.

    A deduction is refused rather than allowed to overdraw - a negative
    wallet is not a state the rest of the ledger knows how to reason about.
    """
    w_res = await db.execute(select(Wallet).where(Wallet.user_id == user_id, Wallet.wallet_type == WalletType.DEFAULT))
    wallet = w_res.scalar_one_or_none()
    if not wallet:
        raise HTTPException(status_code=404, detail="Customer wallet not found")

    ref_type = LedgerRefType.REFUND if req.reason.upper() == "REFUND" else LedgerRefType.ADMIN_ADJUSTMENT
    label = "refund" if ref_type == LedgerRefType.REFUND else "deduction"
    try:
        entry = await LedgerService.debit(
            db, wallet.id, Decimal(str(req.amount)), ref_type,
            description=req.description or f"Admin {label} by {admin_user.username}",
            idempotency_key=None,
        )
    except ValueError as e:
        # "Insufficient wallet balance" is the customer's balance being too
        # small, not a server fault.
        raise HTTPException(status_code=400, detail=str(e))

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="ADMIN_DEDUCT_CUSTOMER_WALLET",
        before_state={"target_user_id": user_id, "balance": str(entry.balance_before)},
        after_state={
            "target_user_id": user_id, "amount": str(req.amount), "reason": req.reason,
            "new_balance": str(entry.balance_after),
        },
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "new_balance": float(entry.balance_after)}


@router.post("/customers/{user_id}/wallet/recharge", dependencies=[Depends(require_admin)])
async def recharge_customer_wallet(
    user_id: str,
    req: RechargeWalletRequest,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    w_res = await db.execute(select(Wallet).where(Wallet.user_id == user_id, Wallet.wallet_type == WalletType.DEFAULT))
    wallet = w_res.scalar_one_or_none()
    if not wallet:
        raise HTTPException(status_code=404, detail="Customer wallet not found")

    entry = await LedgerService.credit(
        db, wallet.id, req.amount,
        LedgerRefType.ADMIN_ADJUSTMENT,
        ref_id=None,
        description=req.description or f"Admin balance recharge by {admin_user.username}",
        idempotency_key=None
    )

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="ADMIN_RECHARGE_CUSTOMER_WALLET",
        after_state={"target_user_id": user_id, "amount": str(req.amount), "new_balance": str(entry.balance_after)},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "new_balance": float(entry.balance_after)}


async def _send_order_confirmation_background(email: str, order_no: str, product_title: str, iccid: str, lpa_string: str, **details):
    # Own session, not the request's - that one closes as soon as the
    # response is returned, before this background task gets to run.
    # Mirrors the same helper in orders.py / payments.py.
    async with AsyncSessionLocal() as bg_db:
        try:
            await EmailService.send_order_confirmation(bg_db, email, order_no, product_title, iccid, lpa_string, **details)
        except Exception as e:
            logger.warning("order_confirmation_email_background_task_failed", email=email, error=str(e))


class AdminPurchaseEsimRequest(BaseModel):
    product_id: str


@router.post("/customers/{user_id}/purchase-esim", dependencies=[Depends(require_admin)])
async def admin_purchase_esim_for_customer(
    user_id: str,
    req: AdminPurchaseEsimRequest,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    """Admin-triggered purchase on behalf of an existing customer - charges
    the customer's own wallet (not the admin's), same as if they'd bought
    it themselves. Not a reseller order (no commission)."""
    target_res = await db.execute(select(User).where(User.id == user_id))
    target = target_res.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Customer not found")

    p_res = await db.execute(
        select(Product).where(
            Product.id == req.product_id, Product.is_active == True,
            supplier_visible_filter(Product.supplier_reference, await get_enabled_suppliers(db)),
        )
    )
    product = p_res.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found or inactive")

    total_cost = Decimal(str(product.retail_price))
    w_res = await db.execute(select(Wallet).where(Wallet.user_id == target.id, Wallet.wallet_type == WalletType.DEFAULT))
    wallet = w_res.scalar_one_or_none()
    if not wallet or Decimal(str(wallet.balance)) < total_cost:
        raise HTTPException(status_code=400, detail="Customer has insufficient wallet balance.")

    order_no = f"ADM-{bd_datestamp()}-{uuid.uuid4().hex[:6].upper()}"
    order = Order(
        order_no=order_no,
        buyer_id=target.id,
        beneficiary_id=target.id,
        product_id=product.id,
        total_amount=total_cost,
        cost_amount=product.cost_price,
        currency=product.currency,
        payment_method=PaymentMethod.WALLET,
        status=OrderStatus.PROCESSING,
        is_reseller_order=False,
    )
    db.add(order)
    await db.flush()

    try:
        await LedgerService.debit(
            db, wallet.id, total_cost,
            LedgerRefType.ORDER_PURCHASE,
            ref_id=order.id,
            description=f"Purchase eSIM (admin-assisted): {product.title_en}",
            idempotency_key=f"order-debit-{order.id}"
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    profile = await provision_esim(db, order, product, target.id, admin_user.id, admin_user.role.value)

    if not profile:
        await db.commit()
        raise HTTPException(status_code=502, detail="eSIM provisioning failed. The customer's payment has been refunded to their wallet.")

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="ADMIN_PURCHASE_ESIM_FOR_CUSTOMER",
        after_state={"order_id": order.id, "target_user_id": target.id, "product_id": product.id},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()

    # The customer gets the same eSIM delivery email as a self-service
    # purchase - an admin buying on their behalf shouldn't leave them
    # without the ICCID and activation code.
    if target.email:
        asyncio.create_task(_send_order_confirmation_background(
            target.email, order.order_no, product.title_en, profile.iccid, profile.lpa_string,
            validity_days=product.validity_days,
            data_label="Unlimited" if product.is_unlimited else f"{product.data_amount_gb} GB",
            purchase_reference=profile.supplier_reference,
            purchased_at=order.created_at,
            status_url=esim_telemetry_svc.share_url(profile),
        ))

    return {"order_id": order.id, "order_no": order_no, "status": order.status.value, "iccid": profile.iccid}


# --- Super Admin Controls: Branding, Currency, Languages ---
@router.put("/branding", dependencies=[Depends(require_super_admin)])
async def update_branding(
    req: UpdateBrandingRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    updates = req.model_dump(exclude_unset=True)
    before = {}
    for k, v in updates.items():
        res = await db.execute(select(PlatformSetting).where(PlatformSetting.key == k))
        setting = res.scalar_one_or_none()
        if setting:
            before[k] = setting.value
            setting.value = v
            setting.updated_by_id = admin_user.id
        else:
            setting = PlatformSetting(key=k, value=v, is_public=True, updated_by_id=admin_user.id)
            db.add(setting)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_BRANDING", before_state=before, after_state=updates,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "updated": list(updates.keys())}

class TopupLimitsRequest(BaseModel):
    min: Decimal = Field(..., gt=0)
    max: Decimal = Field(..., gt=0)


@router.get("/dashboard", dependencies=[Depends(require_admin)])
async def admin_dashboard(days: int = Query(30, ge=7, le=365), db: AsyncSession = Depends(get_db)):
    """The Overview tab: KPIs against the previous period, daily trends,
    where sales come from, and what needs attention - one consistent slice."""
    return await build_overview(db, days)


@router.get("/topup-limits", dependencies=[Depends(require_admin)])
async def get_topup_limits_settings(db: AsyncSession = Depends(get_db)):
    minimum, maximum = await topup_limits_svc.get_topup_limits(db)
    return {"min": str(minimum), "max": str(maximum), "currency": settings.BASE_CURRENCY}


@router.put("/topup-limits", dependencies=[Depends(require_super_admin)])
async def update_topup_limits(
    req: TopupLimitsRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Lets a small live-gateway test through without a redeploy - set the
    minimum to a token amount, run the test, then put it back."""
    try:
        change = await topup_limits_svc.set_topup_limits(db, req.min, req.max, admin_user.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_TOPUP_LIMITS", before_state=change["before"], after_state=change["after"],
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()
    minimum, maximum = await topup_limits_svc.get_topup_limits(db)
    return {"min": str(minimum), "max": str(maximum), "currency": settings.BASE_CURRENCY}


class ShurjoPayConfigRequest(BaseModel):
    mode: str = Field(..., pattern="^(live|sandbox)$")
    username: str = Field(..., min_length=1, max_length=100)
    # Blank keeps the saved password - it is never sent back to the browser.
    password: Optional[str] = Field(default=None, max_length=200)
    prefix: str = Field(..., min_length=2, max_length=10)


@router.get("/payment-gateways/shurjopay", dependencies=[Depends(require_super_admin)])
async def get_shurjopay_settings(db: AsyncSession = Depends(get_db)):
    return await gateway_config_svc.describe_shurjopay_config(db)


@router.put("/payment-gateways/shurjopay", dependencies=[Depends(require_super_admin)])
async def update_shurjopay_settings(
    req: ShurjoPayConfigRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        config = await gateway_config_svc.candidate_config(db, req.mode, req.username, req.password, req.prefix)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    change = await gateway_config_svc.save_shurjopay_config(db, config, admin_user.id)
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_SHURJOPAY_CONFIG", before_state=change["before"], after_state=change["after"],
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()
    return await gateway_config_svc.describe_shurjopay_config(db)


@router.delete("/payment-gateways/shurjopay", dependencies=[Depends(require_super_admin)])
async def reset_shurjopay_settings(
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Removes the admin-saved credentials; the server's environment settings apply again."""
    removed = await gateway_config_svc.clear_shurjopay_config(db)
    if removed:
        await AuditService.log_action(
            db, actor_id=admin_user.id, actor_role=admin_user.role.value,
            action="RESET_SHURJOPAY_CONFIG",
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
    await db.commit()
    return await gateway_config_svc.describe_shurjopay_config(db)


@router.post("/payment-gateways/shurjopay/test", dependencies=[Depends(require_super_admin)])
async def test_shurjopay_settings(req: Optional[ShurjoPayConfigRequest] = None, db: AsyncSession = Depends(get_db)):
    """Logs in to ShurjoPay with the form's values (or the active settings)
    to confirm they work before customers depend on them. The token is
    never returned."""
    try:
        config = (
            await gateway_config_svc.candidate_config(db, req.mode, req.username, req.password, req.prefix)
            if req else await gateway_config_svc.get_shurjopay_config(db)
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        data = await ShurjoPayService.authenticate(db, config)
    except Exception as e:
        logger.warning("shurjopay_test_connection_failed", error=str(e))
        return {"ok": False, "mode": config.mode, "message": "Couldn't reach ShurjoPay - try again in a moment"}
    if isinstance(data, dict) and data.get("token"):
        return {"ok": True, "mode": config.mode, "store_id": data.get("store_id"), "message": "Connected - ShurjoPay accepted these credentials"}
    message = (data.get("message") or data.get("sp_message")) if isinstance(data, dict) else None
    return {"ok": False, "mode": config.mode, "message": message or "ShurjoPay rejected these credentials"}


class AIAssistantConfigRequest(BaseModel):
    enabled: bool = True
    # False: connect with the server's AZURE_OPENAI_* settings.
    use_custom: bool = False
    endpoint: Optional[str] = Field(default=None, max_length=300)
    deployment: Optional[str] = Field(default=None, max_length=64)
    # Blank keeps the saved key (same endpoint only) - it is never sent back.
    api_key: Optional[str] = Field(default=None, max_length=512)


async def _ai_candidate(db: AsyncSession, req: AIAssistantConfigRequest):
    try:
        return await ai_config_svc.candidate_config(
            db, enabled=req.enabled, use_custom=req.use_custom,
            endpoint=req.endpoint, deployment=req.deployment, api_key=req.api_key,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/ai-assistant", dependencies=[Depends(require_super_admin)])
async def get_ai_assistant_settings(db: AsyncSession = Depends(get_db)):
    return await ai_config_svc.describe_ai_config(db)


@router.put("/ai-assistant", dependencies=[Depends(require_super_admin)])
async def update_ai_assistant_settings(
    req: AIAssistantConfigRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    config = await _ai_candidate(db, req)
    change = await ai_config_svc.save_ai_config(db, config, admin_user.id)
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_AI_ASSISTANT_CONFIG", before_state=change["before"], after_state=change["after"],
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()
    return await ai_config_svc.describe_ai_config(db)


@router.delete("/ai-assistant", dependencies=[Depends(require_super_admin)])
async def reset_ai_assistant_settings(
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Removes everything saved here; the server's settings apply again, switched on."""
    if await ai_config_svc.clear_ai_config(db):
        await AuditService.log_action(
            db, actor_id=admin_user.id, actor_role=admin_user.role.value,
            action="RESET_AI_ASSISTANT_CONFIG",
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
    await db.commit()
    return await ai_config_svc.describe_ai_config(db)


@router.post("/ai-assistant/test", dependencies=[Depends(require_super_admin)])
async def test_ai_assistant_settings(req: Optional[AIAssistantConfigRequest] = None, db: AsyncSession = Depends(get_db)):
    """Sends one tiny request with the form's values (or the connection in
    use) to confirm it works before customers depend on it. Ignores the
    on/off switch: it tests the connection, not whether replies are on."""
    config = await _ai_candidate(db, req) if req else await ai_config_svc.get_ai_config(db)
    return await ai_svc.check_connection(config)


@router.get("/payment-methods", dependencies=[Depends(require_admin)])
async def list_payment_methods(db: AsyncSession = Depends(get_db)):
    """Full list including inactive methods - admins approve deposits
    against these, so they can see them; only a Super Admin edits."""
    return {"methods": [m.model_dump() for m in await get_payment_methods(db)]}


@router.put("/payment-methods", dependencies=[Depends(require_super_admin)])
async def update_payment_methods(
    req: UpdatePaymentMethodsRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        before, after = await set_payment_methods(db, req.methods, admin_user.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_PAYMENT_METHODS", before_state={"methods": before}, after_state={"methods": after},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()
    return {"methods": after}


@router.get("/legal", dependencies=[Depends(require_admin)])
async def list_legal_for_admin(db: AsyncSession = Depends(get_db)):
    """Raw bodies (placeholders unfilled) plus whether each is still the built-in draft."""
    return {"documents": [await get_legal_document(db, slug) for slug in LEGAL_TITLES]}


@router.put("/legal/{slug}", dependencies=[Depends(require_super_admin)])
async def update_legal_document(
    slug: str,
    req: UpdateLegalDocumentRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
):
    if slug not in LEGAL_TITLES:
        raise HTTPException(status_code=404, detail="Document not found")
    before_body, doc = await save_legal_document(db, slug, req.body, admin_user.id)
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_LEGAL_DOCUMENT",
        before_state={"slug": slug, "chars": len(before_body)},
        after_state={"slug": slug, "chars": len(doc["body"]), "reset_to_default": doc["is_default"]},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()
    return doc


UPLOAD_DIR = Path(settings.UPLOADS_DIR) / "branding"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

BRANDING_UPLOAD_KINDS = {"logo_light", "logo_dark", "favicon", "og_image", "bangla_qr_image"}
UPLOAD_CONTENT_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/svg+xml": ".svg",
    "image/webp": ".webp",
    "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico",
}
MAX_UPLOAD_BYTES = 2 * 1024 * 1024  # 2MB — plenty for a logo/favicon, keeps the shared volume small

@router.post("/branding/upload", dependencies=[Depends(require_super_admin)])
async def upload_branding_asset(
    request: Request,
    kind: str = Form(...),
    file: UploadFile = File(...),
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    if kind not in BRANDING_UPLOAD_KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of {sorted(BRANDING_UPLOAD_KINDS)}")
    ext = UPLOAD_CONTENT_TYPES.get(file.content_type)
    if not ext:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {file.content_type}")

    contents = await file.read()
    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="File too large (max 2MB)")

    filename = f"{kind}-{uuid.uuid4().hex}{ext}"
    (UPLOAD_DIR / filename).write_bytes(contents)
    # Served by the StaticFiles mount at /api/v1/uploads (see main.py) - kept
    # under the existing /api/v1 prefix so it rides the same Dokploy/Traefik
    # routing rule as every other endpoint instead of needing a new one.
    url = f"/api/v1/uploads/branding/{filename}"

    res = await db.execute(select(PlatformSetting).where(PlatformSetting.key == kind))
    setting = res.scalar_one_or_none()
    before = {kind: setting.value if setting else None}
    if setting:
        setting.value = url
        setting.updated_by_id = admin_user.id
    else:
        db.add(PlatformSetting(key=kind, value=url, is_public=True, updated_by_id=admin_user.id))

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPLOAD_BRANDING_ASSET", before_state=before, after_state={kind: url},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "kind": kind, "url": url}

@router.put("/currencies/override", dependencies=[Depends(require_super_admin)])
async def override_currency_rate(
    req: CurrencyOverrideRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(CurrencyRate).where(CurrencyRate.currency_code == req.currency_code.upper()))
    rate_obj = res.scalar_one_or_none()
    if not rate_obj:
        raise HTTPException(status_code=404, detail="Currency not supported")

    before = {"is_manual_override": rate_obj.is_manual_override, "manual_rate": float(rate_obj.manual_rate or 0)}
    rate_obj.is_manual_override = req.is_manual_override
    if req.is_manual_override and req.manual_rate:
        rate_obj.manual_rate = req.manual_rate
        rate_obj.source = "MANUAL_OVERRIDE"
    else:
        rate_obj.source = "AUTO_API"

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="CURRENCY_RATE_OVERRIDE", before_state=before,
        after_state={"currency": req.currency_code, "override": req.is_manual_override, "rate": float(req.manual_rate or 0)},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "currency": req.currency_code}

@router.put("/languages/toggle", dependencies=[Depends(require_super_admin)])
async def toggle_language(
    req: LanguageToggleRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(Language).where(Language.code == req.code.lower()))
    lang = res.scalar_one_or_none()
    if not lang:
        raise HTTPException(status_code=404, detail="Language not found")

    before = {"is_active": lang.is_active}
    lang.is_active = req.is_active
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="LANGUAGE_TOGGLE", before_state=before, after_state={"code": req.code, "is_active": req.is_active},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "language": req.code, "is_active": req.is_active}

@router.get("/languages", dependencies=[Depends(require_super_admin)])
async def get_all_languages(db: AsyncSession = Depends(get_db)):
    """Unlike the public GET /settings/languages (active-only, for the
    storefront switcher), this returns every language including inactive
    ones so the Super Admin manager can re-activate them."""
    res = await db.execute(select(Language))
    return res.scalars().all()

@router.post("/languages", dependencies=[Depends(require_super_admin)])
async def create_language(
    req: LanguageCreateRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    code = req.code.lower()
    res = await db.execute(select(Language).where(Language.code == code))
    if res.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Language already exists")

    db.add(Language(code=code, name=req.name, native_name=req.native_name, flag_emoji=req.flag_emoji, is_active=True, is_rtl=req.is_rtl))

    seeded_keys = 0
    if req.seed_from_english:
        for namespace, key, value in flatten(EN_TRANSLATIONS):
            db.add(Translation(language_code=code, namespace=namespace, key=key, value=value, is_machine_translated=True))
            seeded_keys += 1

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="CREATE_LANGUAGE", after_state={"code": code, "seeded_keys": seeded_keys},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "code": code, "seeded_keys": seeded_keys}

@router.put("/translations", dependencies=[Depends(require_super_admin)])
async def upsert_translation(
    req: TranslationUpsertRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    code = req.language_code.lower()
    lang_res = await db.execute(select(Language).where(Language.code == code))
    if not lang_res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Language not found")

    res = await db.execute(
        select(Translation).where(
            Translation.language_code == code,
            Translation.namespace == req.namespace,
            Translation.key == req.key,
        )
    )
    entry = res.scalar_one_or_none()
    before = {"value": entry.value} if entry else None
    if entry:
        entry.value = req.value
        entry.is_machine_translated = False
        entry.updated_by_id = admin_user.id
    else:
        db.add(Translation(
            language_code=code, namespace=req.namespace, key=req.key, value=req.value,
            is_machine_translated=False, updated_by_id=admin_user.id
        ))

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_TRANSLATION", before_state=before,
        after_state={"language_code": code, "namespace": req.namespace, "key": req.key, "value": req.value},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success"}

@router.post("/languages/{code}/auto-translate", dependencies=[Depends(require_super_admin)])
async def auto_translate_language(
    code: str,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    """Fills every English key missing for this language with a placeholder
    copy of the English string, flagged is_machine_translated=True for later
    human review. No external machine-translation provider is configured in
    this deployment (VivaPe/ShurjoPay credentials are the only third-party
    integrations wired up) — this is an honest placeholder, not a real
    translation, and exists so the language is immediately usable (with
    English text) rather than showing blank strings."""
    code = code.lower()
    res = await db.execute(select(Language).where(Language.code == code))
    if not res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Language not found")

    existing_res = await db.execute(select(Translation.namespace, Translation.key).where(Translation.language_code == code))
    existing = {(ns, key) for ns, key in existing_res.all()}

    filled = 0
    for namespace, key, value in flatten(EN_TRANSLATIONS):
        if (namespace, key) not in existing:
            db.add(Translation(language_code=code, namespace=namespace, key=key, value=value, is_machine_translated=True))
            filled += 1

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="AUTO_TRANSLATE_LANGUAGE", after_state={"language_code": code, "filled_keys": filled},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "filled_keys": filled}

# --- 360 Log Viewers ---
@router.get("/audit-logs", dependencies=[Depends(require_super_admin)])
async def get_audit_logs(limit: int = 50, db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit))
    return res.scalars().all()

@router.get("/audit-logs/summary", dependencies=[Depends(require_admin)])
async def get_audit_logs_summary(limit: int = 50, db: AsyncSession = Depends(get_db)):
    """Admin (Ops) gets a summarized view - action, actor, timestamp - with
    none of the forensic detail (before/after diffs, IP, user agent) the
    full /audit-logs endpoint carries. That detail stays Super-Admin-only;
    plain Admins previously had no visibility into audit logs at all."""
    res = await db.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit))
    logs = res.scalars().all()

    action_counts_res = await db.execute(
        select(AuditLog.action, func.count(AuditLog.id)).group_by(AuditLog.action)
    )
    return {
        "action_counts": {action: count for action, count in action_counts_res.all()},
        "recent": [
            {"id": l.id, "action": l.action, "actor_role": l.actor_role, "created_at": l.created_at}
            for l in logs
        ],
    }

@router.get("/supplier-logs", dependencies=[Depends(require_admin)])
async def get_supplier_logs(limit: int = 50, db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(SupplierTransactionLog).order_by(SupplierTransactionLog.created_at.desc()).limit(limit))
    return res.scalars().all()





# --- Admin Reports: who is holding wallet balance ---

_WALLET_COLUMNS = [
    report_export_svc.Column("customer_name", "Customer", 22),
    report_export_svc.Column("email", "Email", 30),
    report_export_svc.Column("phone", "Phone", 16),
    report_export_svc.Column("role", "Role", 12),
    report_export_svc.Column("status", "Status", 10),
    report_export_svc.Column("default_balance", "Cash (EUR)", 13, number_format='"€"#,##0.00'),
    report_export_svc.Column("reward_balance", "Reward (EUR)", 13, number_format='"€"#,##0.00'),
    report_export_svc.Column("commission_balance", "Commission (EUR)", 16, number_format='"€"#,##0.00'),
    report_export_svc.Column("total_balance", "Total (EUR)", 13, number_format='"€"#,##0.00'),
    report_export_svc.Column("last_activity", "Last activity", 20),
    report_export_svc.Column("created_at", "Joined", 20),
]

_WALLET_TITLE = "Customer wallet balances"


def _wallet_summary(summary: dict) -> list:
    return [
        ("Wallet holders:", summary["wallet_holders"]),
        ("Cash held:", f"€{summary['total_default_eur']}"),
        ("Reward credit:", f"€{summary['total_reward_eur']}"),
        ("Commission owed:", f"€{summary['total_commission_eur']}"),
        ("All wallets:", f"€{summary['total_all_eur']}"),
    ]


@router.get("/reports/wallets", dependencies=[Depends(require_admin)])
async def wallet_balances_report(
    search: str | None = None,
    sort: str = "total",
    descending: bool = True,
    min_balance: Decimal | None = None,
    limit: int = 500,
    db: AsyncSession = Depends(get_db),
):
    """Every wallet holder with each balance kept separate - cash, reward
    credit and commission are not interchangeable."""
    return await build_wallet_report(
        db, search=search, sort=sort, descending=descending,
        min_balance=min_balance, limit=limit,
    )


@router.get("/reports/wallets/export", dependencies=[Depends(require_admin)])
async def wallet_balances_export(
    fmt: str = "csv",
    search: str | None = None,
    sort: str = "total",
    descending: bool = True,
    min_balance: Decimal | None = None,
    db: AsyncSession = Depends(get_db),
):
    data = await build_wallet_report(
        db, search=search, sort=sort, descending=descending, min_balance=min_balance, limit=2000)
    rows, summary = data["items"], data["summary"]
    name = f"wallet-balances-{bd_datestamp()}"

    if fmt == "xlsx":
        content = report_export_svc.to_xlsx(
            _WALLET_COLUMNS, rows, title=_WALLET_TITLE, summary=_wallet_summary(summary))
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"{name}.xlsx"
    elif fmt == "pdf":
        content = report_export_svc.to_pdf(
            _WALLET_COLUMNS, rows, title=_WALLET_TITLE, summary=_wallet_summary(summary))
        media = "application/pdf"
        filename = f"{name}.pdf"
    else:
        content = report_export_svc.to_csv(_WALLET_COLUMNS, rows)
        media = "text/csv"
        filename = f"{name}.csv"

    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# --- Admin: quick eSIM lookup for the dashboard widget ---

@router.get("/esims/search", dependencies=[Depends(require_admin)])
async def quick_search_esims(
    query: str | None = None,
    status: str | None = None,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
):
    """One box over ICCID, order number, VivaPe transaction, email, phone
    and name - support is handed whichever of those the customer has."""
    return await search_esims(db, query=query, status=status, limit=limit)


@router.get("/esims/counts", dependencies=[Depends(require_admin)])
async def quick_esim_counts(db: AsyncSession = Depends(get_db)):
    return await esim_counts(db)


# --- eSIM Access lifecycle actions (suspend/unsuspend/revoke/cancel/SMS) ---
# and account-level balance/webhook registration. All confirmed against the
# real partner console (console.esimaccess.com) on 2026-11-12: an In-Use
# eSIM's own Action tab offers exactly Top Up / Suspend / Revoke; an
# unused ("New") one additionally offers Cancel - matching the reference
# doc's "cancel is unused/inactive only" note exactly.

class EsimSendSmsRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=500)


class EsimAccessWebhookRequest(BaseModel):
    webhook_url: Optional[str] = None


async def _load_esimaccess_profile(db: AsyncSession, esim_id: str) -> ESIMProfile:
    profile = (await db.execute(select(ESIMProfile).where(ESIMProfile.id == esim_id))).scalar_one_or_none()
    if not profile:
        raise HTTPException(status_code=404, detail="eSIM not found")
    order = (await db.execute(select(Order).where(Order.id == profile.order_id))).scalar_one_or_none()
    product = (
        await db.execute(select(Product).where(Product.id == order.product_id))
    ).scalar_one_or_none() if order else None
    if not product or product.supplier_reference != "esimaccess":
        raise HTTPException(status_code=400, detail="This action is only available for eSIM Access eSIMs")
    if not profile.iccid:
        raise HTTPException(status_code=400, detail="This eSIM has no ICCID yet")
    return profile


async def _log_esimaccess_lifecycle_action(
    db: AsyncSession, request: Request, admin_user: User, action: str, profile: ESIMProfile,
) -> None:
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value, action=action,
        after_state={"esim_id": profile.id, "iccid": profile.iccid},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )


@router.post("/esims/{esim_id}/suspend", dependencies=[Depends(require_admin)])
async def admin_suspend_esim(
    esim_id: str, request: Request, admin_user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
):
    profile = await _load_esimaccess_profile(db, esim_id)
    try:
        await ESIMAccessAdapter.suspend_esim(db, iccid=profile.iccid)
    except ESIMAccessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if profile.status != ESIMStatus.SUSPENDED:
        profile.status_before_suspend = profile.status
    profile.status = ESIMStatus.SUSPENDED
    await _log_esimaccess_lifecycle_action(db, request, admin_user, "ESIMACCESS_SUSPEND", profile)
    await db.commit()
    return {"status": "success"}


@router.post("/esims/{esim_id}/unsuspend", dependencies=[Depends(require_admin)])
async def admin_unsuspend_esim(
    esim_id: str, request: Request, admin_user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
):
    profile = await _load_esimaccess_profile(db, esim_id)
    try:
        await ESIMAccessAdapter.unsuspend_esim(db, iccid=profile.iccid)
    except ESIMAccessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Back to what it was before the suspend (saved by admin_suspend_esim
    # or by a telemetry sync). A profile suspended before that was saved
    # gets ACTIVE, the closest meaning of "back in service".
    profile.status = profile.status_before_suspend or ESIMStatus.ACTIVE
    profile.status_before_suspend = None
    await _log_esimaccess_lifecycle_action(db, request, admin_user, "ESIMACCESS_UNSUSPEND", profile)
    await db.commit()
    return {"status": "success"}


@router.post("/esims/{esim_id}/revoke", dependencies=[Depends(require_admin)])
async def admin_revoke_esim(
    esim_id: str, request: Request, admin_user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
):
    """Force-removes an ACTIVE eSIM - confirmed live (console's own label:
    "Force remove an eSIM while in use (No refund)") not refundable, unlike
    cancel below. Use for fraud/abuse/support escalations, never as a
    cheaper alternative to cancel."""
    profile = await _load_esimaccess_profile(db, esim_id)
    try:
        await ESIMAccessAdapter.revoke_esim(db, iccid=profile.iccid)
    except ESIMAccessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    profile.status = ESIMStatus.REVOKED
    await _log_esimaccess_lifecycle_action(db, request, admin_user, "ESIMACCESS_REVOKE", profile)
    await db.commit()
    return {"status": "success"}


@router.post("/esims/{esim_id}/cancel", dependencies=[Depends(require_admin)])
async def admin_cancel_esim(
    esim_id: str, request: Request, admin_user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
):
    """Unused/inactive profile only - confirmed live (console's own label:
    "Cancel and refund unused eSIM") refunds to the eSIM Access ACCOUNT
    balance, not to this project's customer wallet - there is no customer
    charge to reverse here since this project pays eSIM Access per order,
    not per eSIM. Never call this on an in-use eSIM; eSIM Access itself
    only shows this action for a "New" one."""
    profile = await _load_esimaccess_profile(db, esim_id)
    try:
        await ESIMAccessAdapter.cancel_esim(db, iccid=profile.iccid)
    except ESIMAccessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    was_cancelled = profile.status == ESIMStatus.CANCELLED
    profile.status = ESIMStatus.CANCELLED
    await _log_esimaccess_lifecycle_action(db, request, admin_user, "ESIMACCESS_CANCEL", profile)
    # Same rule as a cancel seen from the eSIM Access console (owner,
    # 2026-12-08): the customer is refunded only if the eSIM never reached
    # a phone, judged from the last live-status snapshot.
    refunded = False
    if not was_cancelled:
        snapshot = (await db.execute(
            select(ESIMTelemetry).where(ESIMTelemetry.esim_profile_id == profile.id)
        )).scalar_one_or_none()
        installed = bool(snapshot and snapshot.is_installed)
        if esim_telemetry_svc.never_installed(
            profile, was_installed=installed, is_installed=installed,
            smdp_status=snapshot.smdp_status if snapshot else None,
        ):
            order = await db.get(Order, profile.order_id)
            if order is not None:
                refunded = await refund_cancelled_esim(db, order, source="admin_cancel")
    await db.commit()
    return {"status": "success", "customer_refunded": refunded}


@router.post("/esims/{esim_id}/send-sms", dependencies=[Depends(require_admin)])
async def admin_send_sms_to_esim(
    esim_id: str, req: EsimSendSmsRequest, request: Request,
    admin_user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
):
    profile = await _load_esimaccess_profile(db, esim_id)
    try:
        await ESIMAccessAdapter.send_sms(db, iccid=profile.iccid, message=req.message)
    except ESIMAccessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value, action="ESIMACCESS_SEND_SMS",
        after_state={"esim_id": profile.id, "iccid": profile.iccid, "message_length": len(req.message)},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()
    return {"status": "success"}


@router.get("/esimaccess/balance", dependencies=[Depends(require_admin)])
async def get_esimaccess_balance(db: AsyncSession = Depends(get_db)):
    try:
        balance = await ESIMAccessAdapter.get_balance(db)
    except ESIMAccessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"balance": str(balance), "currency": "USD"}


@router.get("/esimaccess/webhook", dependencies=[Depends(require_admin)])
async def get_esimaccess_webhook(db: AsyncSession = Depends(get_db)):
    try:
        result = await ESIMAccessAdapter.get_webhook_url(db)
    except ESIMAccessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"webhook_url": (result or {}).get("webhook")}


@router.post("/esimaccess/webhook", dependencies=[Depends(require_admin)])
async def set_esimaccess_webhook(
    req: EsimAccessWebhookRequest, request: Request,
    admin_user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
):
    """Defaults to this project's own webhook receiver
    (app/api/v1/esimaccess_webhook.py) under the public frontend domain,
    which is how /api/v1/... is actually reverse-proxied in production -
    an admin only needs to override this for a non-standard deployment."""
    url = req.webhook_url or f"{settings.FRONTEND_BASE_URL}/api/v1/webhooks/esimaccess"
    try:
        await ESIMAccessAdapter.set_webhook_url(db, url)
    except ESIMAccessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="ESIMACCESS_SET_WEBHOOK", after_state={"webhook_url": url},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()
    return {"status": "success", "webhook_url": url}


# --- Admin Reports: eSIMs VivaPe charged us for that no customer received ---

_UNUSED_ESIM_COLUMNS = [
    report_export_svc.Column("type", "Type", 8),
    report_export_svc.Column("reason", "Reason", 18),
    report_export_svc.Column("order_status", "Order status", 13),
    report_export_svc.Column("order_no", "Order No", 22),
    report_export_svc.Column("purchased_at", "Purchased (BD time)", 20),
    report_export_svc.Column("customer_name", "Customer", 20),
    report_export_svc.Column("customer_email", "Email", 28),
    report_export_svc.Column("customer_phone", "Phone", 16),
    report_export_svc.Column("country", "Destination", 16),
    report_export_svc.Column("product", "Package", 32),
    report_export_svc.Column("vivape_trx_id", "VivaPe Trx", 12),
    report_export_svc.Column("iccid", "ICCID", 24),
    report_export_svc.Column("supplier_status", "Supplier status", 22),
    report_export_svc.Column("data_used_mb", "Data used (MB)", 14),
    report_export_svc.Column("supplier_cost_eur", "Cost (EUR)", 12, number_format='"€"#,##0.00'),
    report_export_svc.Column("customer_refunded_eur", "Refunded (EUR)", 14, number_format='"€"#,##0.00'),
]

_UNUSED_ESIM_TITLE = "Unused eSIMs — paid to VivaPe, never delivered to a customer"


def _unused_esim_summary(summary: dict) -> list:
    return [
        ("Generated:", summary["generated_at"]),
        ("Total eSIMs:", summary["count"]),
        ("Real customers:", f"{summary['real_count']} (€{summary['real_cost_eur']})"),
        ("Testing:", f"{summary['test_count']} (€{summary['test_cost_eur']})"),
        ("Total supplier cost:", f"€{summary['supplier_cost_eur']}"),
        ("ICCIDs resolved:", f"{summary['iccids_resolved']} of {summary['count']}"),
    ]


async def _unused_esim_data(db, search, date_from, date_to, report_type, resolve_iccids=True):
    return await build_unused_esim_report(
        db, search=search, date_from=date_from, date_to=date_to,
        include_type=report_type, resolve_iccids=resolve_iccids,
    )


@router.get("/reports/unused-esims", dependencies=[Depends(require_admin)])
async def unused_esims_report(
    search: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    report_type: str | None = None,
    resolve_iccids: bool = True,
    db: AsyncSession = Depends(get_db),
):
    """Every order VivaPe billed us for whose customer never received an
    eSIM. ICCIDs are fetched live from VivaPe because no ESIMProfile was
    ever created for these - resolve_iccids=false skips that for a fast
    on-screen list."""
    return await _unused_esim_data(db, search, date_from, date_to, report_type, resolve_iccids)


@router.get("/reports/unused-esims/export", dependencies=[Depends(require_admin)])
async def unused_esims_export(
    fmt: str = "csv",
    search: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    report_type: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    data = await _unused_esim_data(db, search, date_from, date_to, report_type)
    rows, summary = data["items"], data["summary"]
    stamp = bd_datestamp()
    name = f"unused-esims-{stamp}"

    if fmt == "xlsx":
        content = report_export_svc.to_xlsx(
            _UNUSED_ESIM_COLUMNS, rows, title=_UNUSED_ESIM_TITLE, summary=_unused_esim_summary(summary))
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"{name}.xlsx"
    elif fmt == "pdf":
        content = report_export_svc.to_pdf(
            _UNUSED_ESIM_COLUMNS, rows, title=_UNUSED_ESIM_TITLE, summary=_unused_esim_summary(summary))
        media = "application/pdf"
        filename = f"{name}.pdf"
    else:
        content = report_export_svc.to_csv(_UNUSED_ESIM_COLUMNS, rows)
        media = "text/csv"
        filename = f"{name}.csv"

    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


class TestIdentifiersRequest(BaseModel):
    identifiers: list[str]


@router.get("/reports/test-identifiers", dependencies=[Depends(require_admin)])
async def get_test_esim_identifiers(db: AsyncSession = Depends(get_db)):
    """Emails and ICCIDs the business has marked as their own testing, so
    the supplier report can separate real sales from test purchases."""
    return {"identifiers": sorted(await get_test_identifiers(db))}


@router.put("/reports/test-identifiers", dependencies=[Depends(require_admin)])
async def update_test_esim_identifiers(
    req: TestIdentifiersRequest,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    before = sorted(await get_test_identifiers(db))
    after = await set_test_identifiers(db, req.identifiers, admin_user.id)
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_TEST_ESIM_IDENTIFIERS",
        before_state={"identifiers": before}, after_state={"identifiers": after},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()
    return {"identifiers": after}

# --- Admin Operations: Customer Orders Viewer ---
@router.get("/orders", dependencies=[Depends(require_admin)])
async def get_all_orders(limit: int = 100, db: AsyncSession = Depends(get_db)):
    # Orders carry a buyer AND a beneficiary, which are the same person for
    # a normal sale and different ones whenever a shop or an admin bought
    # for a customer. Two aliases of users, so both can be named.
    beneficiary = aliased(User)
    res = await db.execute(
        select(Order, User, Product, ESIMProfile, beneficiary)
        .join(User, Order.buyer_id == User.id)
        .join(Product, Order.product_id == Product.id)
        .join(beneficiary, Order.beneficiary_id == beneficiary.id)
        .outerjoin(ESIMProfile, Order.id == ESIMProfile.order_id)
        .order_by(Order.created_at.desc())
        .limit(limit)
    )
    return [
        {
            "id": o.id,
            "order_no": o.order_no,
            # The buyer - who paid. For a merchant sale that is the shop,
            # not the traveller, which is why the two are reported apart:
            # a list showing only one of them cannot answer "who is this
            # eSIM actually for".
            "username": u.username,
            "email": u.email,
            "bought_for_username": b.username,
            "bought_for_email": b.email,
            "bought_for_phone": b.phone,
            "bought_for_self": o.buyer_id == o.beneficiary_id,
            "product_title": p.title_en,
            "total_amount": float(o.total_amount),
            "currency": o.currency,
            "status": o.status.value,
            "created_at": o.created_at,
            # Support-tooling data: without this an admin looking into a
            # "my eSIM won't install" ticket had no way to see the actual
            # ICCID/QR/LPA from this screen.
            "iccid": profile.iccid if profile else None,
            "lpa_string": profile.lpa_string if profile else None,
            "qr_code_data": profile.qr_code_data if profile else None,
            "smdp_address": profile.smdp_address if profile else None,
            "esim_status": profile.status.value if profile else None,
            "is_mock_fallback": profile.is_mock_fallback if profile else None,
            # So the row can pull live carrier telemetry on demand via
            # GET /esims/{id}/status, which staff are allowed to read.
            "esim_id": profile.id if profile else None,
            "activated_at": profile.activated_at if profile else None,
            "expires_at": profile.expires_at if profile else None,
        }
        for o, u, p, profile, b in res.all()
    ]

# --- Admin Operations: Catalog Editor ---
@router.get("/catalog", dependencies=[Depends(require_admin)])
async def get_admin_catalog(
    q: str | None = None,
    country_iso: str | None = None,
    is_active: bool | None = None,
    featured_only: bool = False,
    highlighted_only: bool = False,
    limit: int = 100,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
):
    """Searchable, paged product list. Syncing every country (not just ten)
    grew this from ~135 rows to thousands, so returning a flat newest-200
    slice was no longer a usable way for an admin to find one product.
    featured_only is the quick way to review every currently-recommended
    pick across the whole catalog in one screen; highlighted_only is the
    same for is_storefront_highlight (GET /catalog/featured's picks)."""
    limit = max(1, min(limit, 200))
    filters = []
    if q:
        term = f"%{q.strip()}%"
        filters.append(Product.title_en.ilike(term) | Country.name_en.ilike(term))
    if country_iso:
        filters.append(Country.iso2 == country_iso.strip().upper())
    if is_active is not None:
        filters.append(Product.is_active == is_active)
    if featured_only:
        filters.append(Product.is_featured == True)  # noqa: E712
    if highlighted_only:
        filters.append(Product.is_storefront_highlight == True)  # noqa: E712

    base = select(Product, Country).join(Country, Product.country_id == Country.id)
    if filters:
        base = base.where(*filters)

    count_q = select(func.count()).select_from(Product).join(Country, Product.country_id == Country.id)
    if filters:
        count_q = count_q.where(*filters)
    total = (await db.execute(count_q)).scalar_one()

    res = await db.execute(
        base.order_by(Country.name_en.asc(), Product.data_amount_gb.asc())
        .limit(limit)
        .offset(max(0, offset))
    )
    return {
        "total": total,
        "limit": limit,
        "offset": max(0, offset),
        "items": [
            {
                "id": p.id,
                "title": p.title_en,
                "country": c.name_en,
                "country_iso": c.iso2,
                "data_gb": float(p.data_amount_gb),
                "is_unlimited": bool(p.is_unlimited),
                "validity_days": p.validity_days,
                "cost_price": float(p.cost_price),
                "retail_price": float(p.retail_price),
                "currency": p.currency,
                "supplier_reference": p.supplier_reference,
                "coverage_networks": p.coverage_networks,
                
                "is_active": p.is_active,
                "is_featured": p.is_featured,
                "is_storefront_highlight": p.is_storefront_highlight,
            }
            for p, c in res.all()
        ],
    }

@router.get("/catalog/export.xlsx", dependencies=[Depends(require_admin)])
async def export_catalog_xlsx(
    q: str | None = None,
    country_iso: str | None = None,
    is_active: bool | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Every product matching the same filters as the catalog list (all of
    them by default) as a formatted Excel workbook."""
    content = await build_catalog_workbook(db, q=q, is_active=is_active, country_iso=country_iso)
    filename = f"triptel-catalog-{datetime.now(timezone.utc).date()}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/supplier-settings", dependencies=[Depends(require_admin)])
async def get_supplier_settings(db: AsyncSession = Depends(get_db)):
    """Every supplier catalog_parsing recognises, with its label and
    current on/off state - what the admin console renders as checkboxes."""
    return {"suppliers": await serialize_all(db)}


class SupplierSettingsRequest(BaseModel):
    enabled_suppliers: list[str]


@router.put("/supplier-settings", dependencies=[Depends(require_super_admin)])
async def update_supplier_settings(
    req: SupplierSettingsRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    """Which suppliers' products a customer or partner can browse and buy.
    Super-admin-only, the same gate as the global selling-profit percentage
    (PUT /pricing) - this changes what the entire storefront offers, not one
    product. Never deletes or deactivates anything: a disabled supplier's
    products stay exactly as they are in the catalog, just unreachable by a
    customer or partner until re-enabled."""
    try:
        change = await set_enabled_suppliers(db, req.enabled_suppliers, admin_user.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_ENABLED_SUPPLIERS",
        before_state={"enabled_suppliers": change["before"]},
        after_state={"enabled_suppliers": change["after"]},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"suppliers": await serialize_all(db)}


@router.get("/countries", dependencies=[Depends(require_admin)])
async def list_admin_countries(search: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    """Every destination with inventory, for the Popular Destinations admin
    panel - not filtered to is_popular, so an admin can both add new ones
    and remove existing ones from the home page."""
    has_products = select(Product.id).where(Product.country_id == Country.id, Product.is_active == True).exists()  # noqa: E712
    query = select(Country).where(Country.is_active == True, has_products)
    if search:
        query = query.where(Country.name_en.ilike(f"%{search}%") | Country.iso2.ilike(f"%{search}%"))
    res = await db.execute(query.order_by(Country.popular_order.asc(), Country.name_en.asc()))
    countries = res.scalars().all()
    return {
        "countries": [
            {"id": c.id, "iso2": c.iso2, "name_en": c.name_en, "flag_url": c.flag_url,
             "image_url": c.image_url,
             "is_popular": c.is_popular, "popular_order": c.popular_order}
            for c in countries
        ]
    }


class CountryImageRequest(BaseModel):
    # FR-M01. null or "" clears it. https only: the storefront and the app
    # are served over https, so an http image would be blocked or insecure.
    image_url: Optional[str] = Field(None, max_length=500)

    @field_validator("image_url")
    @classmethod
    def _https_or_empty(cls, v: Optional[str]) -> Optional[str]:
        v = (v or "").strip()
        if not v:
            return None
        if not v.lower().startswith("https://") or " " in v:
            raise ValueError("Use a full https:// image URL, or leave it empty to remove the photo")
        return v


@router.put("/countries/{country_id}/image", dependencies=[Depends(require_admin)])
async def update_country_image(
    country_id: int,
    req: CountryImageRequest,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    """FR-M01: set or clear a destination's photo (Country.image_url). Same
    gate as editing a product (PUT /catalog/{id}): storefront content, not
    a platform-wide setting."""
    country = (await db.execute(select(Country).where(Country.id == country_id))).scalar_one_or_none()
    if not country:
        raise HTTPException(status_code=404, detail="Country not found")
    before = country.image_url
    country.image_url = req.image_url
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_COUNTRY_IMAGE",
        before_state={"country_id": country.id, "image_url": before},
        after_state={"country_id": country.id, "image_url": country.image_url},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"id": country.id, "name_en": country.name_en, "image_url": country.image_url}


DESTINATION_IMAGE_DIR = Path(settings.UPLOADS_DIR) / "destinations"


@router.post("/countries/{country_id}/image/upload", dependencies=[Depends(require_admin)])
async def upload_country_image(
    country_id: int,
    request: Request,
    file: UploadFile = File(...),
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    """FR-M01: upload a destination photo instead of pasting a URL. The
    file is always compressed (image_svc.compress_photo: upright, metadata
    stripped, max 1600px, WebP) before it is stored. It is served from the
    public uploads mount, and image_url is stored as a full https URL on
    this site, the same shape a pasted URL has, so clients need nothing
    new. A replaced photo's old file stays on disk: nothing is deleted."""
    country = (await db.execute(select(Country).where(Country.id == country_id))).scalar_one_or_none()
    if not country:
        raise HTTPException(status_code=404, detail="Country not found")

    raw = await file.read(image_svc.MAX_INPUT_BYTES + 1)
    try:
        photo = image_svc.compress_photo(raw)
    except image_svc.ImageRejected as e:
        raise HTTPException(status_code=400, detail=str(e))

    DESTINATION_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^a-z0-9-]", "", (country.iso2 or "").lower()) or "destination"
    filename = f"{stem}-{uuid.uuid4().hex}.webp"
    (DESTINATION_IMAGE_DIR / filename).write_bytes(photo.data)
    url = f"{settings.FRONTEND_BASE_URL.rstrip('/')}/api/v1/uploads/destinations/{filename}"

    before = country.image_url
    country.image_url = url
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPLOAD_COUNTRY_IMAGE",
        before_state={"country_id": country.id, "image_url": before},
        after_state={
            "country_id": country.id, "image_url": url,
            "original_bytes": photo.original_bytes, "stored_bytes": len(photo.data),
            "width": photo.width, "height": photo.height,
        },
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {
        "id": country.id, "name_en": country.name_en, "image_url": url,
        "original_bytes": photo.original_bytes, "stored_bytes": len(photo.data),
        "width": photo.width, "height": photo.height,
    }


class PopularDestinationEntry(BaseModel):
    id: int
    is_popular: bool
    popular_order: int = 0


class PopularDestinationsRequest(BaseModel):
    # The whole set, replaced atomically - an admin reordering the list sees
    # one save button, not a race between several per-row PATCH calls.
    countries: list[PopularDestinationEntry]


@router.put("/countries/popular", dependencies=[Depends(require_super_admin)])
async def update_popular_destinations(
    req: PopularDestinationsRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    """Which destinations show on the home page, and in what order. Same
    gate as PUT /pricing and PUT /supplier-settings: this changes what
    every visitor sees first, not one record."""
    ids = [e.id for e in req.countries]
    res = await db.execute(select(Country).where(Country.id.in_(ids)))
    by_id = {c.id: c for c in res.scalars().all()}
    before = {c.id: {"is_popular": c.is_popular, "popular_order": c.popular_order} for c in by_id.values()}

    for entry in req.countries:
        country = by_id.get(entry.id)
        if not country:
            raise HTTPException(status_code=404, detail=f"Country {entry.id} not found")
        country.is_popular = entry.is_popular
        country.popular_order = entry.popular_order

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_POPULAR_DESTINATIONS",
        before_state=before,
        after_state={c.id: {"is_popular": c.is_popular, "popular_order": c.popular_order} for c in by_id.values()},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return await list_admin_countries(search=None, db=db)


@router.put("/catalog/{product_id}", dependencies=[Depends(require_admin)])
async def update_product(
    product_id: str,
    req: ProductUpdateRequest,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(Product).where(Product.id == product_id))
    p = res.scalar_one_or_none()
    if not p:
        raise HTTPException(status_code=404, detail="Product not found")

    before = {
        "retail_price": float(p.retail_price), "is_active": p.is_active,
        "is_featured": p.is_featured, "is_storefront_highlight": p.is_storefront_highlight,
    }
    if req.retail_price is not None:
        p.retail_price = Decimal(str(req.retail_price))
    if req.is_active is not None:
        p.is_active = req.is_active
    if req.is_featured is not None:
        p.is_featured = req.is_featured
    if req.is_storefront_highlight is not None:
        p.is_storefront_highlight = req.is_storefront_highlight

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_CATALOG_PRODUCT", before_state=before,
        after_state={
            "product_id": p.id, "retail_price": float(p.retail_price), "is_active": p.is_active,
            "is_featured": p.is_featured, "is_storefront_highlight": p.is_storefront_highlight,
        },
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {
        "status": "success", "product_id": p.id,
        "is_featured": p.is_featured, "is_storefront_highlight": p.is_storefront_highlight,
    }

# --- Pricing: global selling profit % ---

class SellingProfitUpdateRequest(BaseModel):
    selling_profit_pct: Decimal


@router.get("/pricing", dependencies=[Depends(require_admin)])
async def get_pricing(db: AsyncSession = Depends(get_db)):
    pct = await get_selling_profit_pct(db)
    product_count = (await db.execute(select(func.count(Product.id)))).scalar_one()
    return {
        "selling_profit_pct": str(pct),
        "currency": settings.BASE_CURRENCY,
        "product_count": product_count,
        "example": {"cost": "1.00", "selling_price": str(retail_price_for(Decimal("1"), pct))},
    }


@router.put("/pricing", dependencies=[Depends(require_super_admin)])
async def update_pricing(
    req: SellingProfitUpdateRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    """Sets the global selling profit % and immediately reprices every
    product: selling price = supplier cost x (1 + profit / 100)."""
    pct = req.selling_profit_pct.quantize(Decimal("0.01"))
    if pct < 0 or pct > MAX_SELLING_PROFIT_PCT:
        raise HTTPException(status_code=400, detail=f"Selling profit must be between 0 and {MAX_SELLING_PROFIT_PCT}%")

    before = await get_selling_profit_pct(db)
    repriced = await set_selling_profit_pct(db, pct, admin_user.id)
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_SELLING_PROFIT",
        before_state={"selling_profit_pct": str(before)},
        after_state={"selling_profit_pct": str(pct), "products_repriced": repriced},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {
        "selling_profit_pct": str(pct),
        "products_repriced": repriced,
        "example": {"cost": "1.00", "selling_price": str(retail_price_for(Decimal("1"), pct))},
    }


# --- Sales & profit report ---

_CENTS = Decimal("0.01")


def _cents(value) -> Optional[str]:
    return None if value is None else str(Decimal(str(value)).quantize(_CENTS))


def _order_channel(order_no: str) -> str:
    if order_no.startswith("PTR-"):
        return "api"
    if order_no.startswith("ADM-"):
        return "admin"
    return "web"


def _sales_filters(
    date_from: Optional[Date], date_to: Optional[Date], status: str, q: Optional[str],
    plan: Optional[str] = None, validity: Optional[int] = None, channel: Optional[str] = None, country: Optional[str] = None,
    discount_code: Optional[str] = None,
) -> list:
    conditions = []
    if discount_code and discount_code.strip():
        code = discount_svc.normalize_code(discount_code)
        if code == "ANY":
            # "Any code" - every discounted sale, whichever campaign it came from.
            conditions.append(Order.discount_code_id.isnot(None))
        elif code == "NONE":
            conditions.append(Order.discount_code_id.is_(None))
        else:
            conditions.append(Order.discount_code_id.in_(
                select(DiscountCode.id).where(func.upper(DiscountCode.code) == code)
            ))
    if plan:
        if plan not in ("data", "unlimited"):
            raise HTTPException(status_code=400, detail="plan must be 'data' or 'unlimited'")
        conditions.append(Product.is_unlimited == (plan == "unlimited"))
    if validity:
        conditions.append(Product.validity_days == validity)
    if country and country.strip():
        conditions.append(Country.iso2 == country.strip().upper())
    if channel:
        if channel == "api":
            conditions.append(Order.order_no.like("PTR-%"))
        elif channel == "admin":
            conditions.append(Order.order_no.like("ADM-%"))
        elif channel == "web":
            conditions.extend([~Order.order_no.like("PTR-%"), ~Order.order_no.like("ADM-%")])
        else:
            raise HTTPException(status_code=400, detail="channel must be web, api or admin")
    status = (status or "COMPLETED").upper()
    if status != "ALL":
        if status not in OrderStatus.__members__:
            raise HTTPException(status_code=400, detail="Unknown order status")
        conditions.append(Order.status == OrderStatus[status])
    if date_from:
        conditions.append(Order.created_at >= datetime(date_from.year, date_from.month, date_from.day, tzinfo=timezone.utc))
    if date_to:
        end = date_to + timedelta(days=1)
        conditions.append(Order.created_at < datetime(end.year, end.month, end.day, tzinfo=timezone.utc))
    if q and q.strip():
        like = f"%{q.strip()}%"
        conditions.append(or_(
            Order.order_no.ilike(like), User.email.ilike(like), User.username.ilike(like), Product.title_en.ilike(like),
        ))
    return conditions


def _sales_joins(stmt):
    return (
        stmt.join(Product, Order.product_id == Product.id)
        .join(Country, Product.country_id == Country.id)
        .join(User, Order.buyer_id == User.id)
        # Outer: most orders carry no code. discount_code_id is single-valued,
        # so this can't duplicate a row and inflate the aggregates.
        .outerjoin(DiscountCode, Order.discount_code_id == DiscountCode.id)
    )


def _plan_label(product: Product) -> str:
    size = "Unlimited" if product.is_unlimited else f"{Decimal(str(product.data_amount_gb)).normalize():f} GB"
    return f"{size} · {product.validity_days} days"


_SALES_SORTS = {
    "date": lambda: Order.created_at,
    "price": lambda: Order.total_amount,
    "cost": lambda: Order.cost_amount,
    "profit": lambda: Order.total_amount - Order.cost_amount,
    "commission": lambda: Order.reseller_commission_amount,
    "discount": lambda: Order.discount_amount,
    "product": lambda: Product.title_en,
    "country": lambda: Country.iso2,
}


def _sales_order_by(sort: str, direction: str) -> list:
    if sort not in _SALES_SORTS:
        raise HTTPException(status_code=400, detail=f"sort must be one of: {', '.join(_SALES_SORTS)}")
    column = _SALES_SORTS[sort]()
    ordered = column.asc() if direction == "asc" else column.desc()
    # Orders without a cost snapshot sort last either way; newest breaks ties.
    return [ordered.nulls_last(), Order.created_at.desc()]


def _sales_row(order: Order, product: Product, country_iso2: str, buyer: User, discount_code: Optional[str] = None) -> dict:
    # selling_price is what the customer actually paid: total_amount is
    # already net of any discount, so profit here is the real profit and
    # needs no separate adjustment.
    selling = Decimal(str(order.total_amount))
    cost = Decimal(str(order.cost_amount)) if order.cost_amount is not None else None
    commission = Decimal(str(order.reseller_commission_amount or 0))
    discount = Decimal(str(order.discount_amount or 0))
    profit = selling - cost if cost is not None else None
    return {
        "discount_code": discount_code,
        "discount": _cents(discount),
        "list_price": _cents(selling + discount),
        "order_id": order.id,
        "order_no": order.order_no,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "status": order.status.value,
        "channel": _order_channel(order.order_no),
        "payment_method": order.payment_method.value,
        "buyer": {"username": buyer.username, "email": buyer.email},
        "product": product.title_en,
        "plan": _plan_label(product),
        "is_unlimited": bool(product.is_unlimited),
        "validity_days": product.validity_days,
        "country_iso2": country_iso2,
        "currency": order.currency,
        "cost": _cents(cost),
        "selling_price": _cents(selling),
        "profit": _cents(profit),
        # Markup on cost - the same basis as the selling profit % setting.
        "profit_pct": _cents(profit / cost * 100) if cost else None,
        "merchant_commission": _cents(commission),
        "net_profit": _cents(profit - commission) if profit is not None else None,
    }


@router.get("/reports/sales", dependencies=[Depends(require_admin)])
async def sales_report(
    date_from: Optional[Date] = None,
    date_to: Optional[Date] = None,
    status: str = "COMPLETED",
    q: Optional[str] = None,
    plan: Optional[str] = None,
    validity: Optional[int] = None,
    channel: Optional[str] = None,
    country: Optional[str] = None,
    discount_code: Optional[str] = None,
    sort: str = "date",
    direction: str = Query("desc", pattern="^(asc|desc)$"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db)
):
    """Per-transaction base cost, selling price, profit, merchant commission
    and Triptel's net profit, with totals for the filtered range.
    `discount_code` accepts a code, ANY (every discounted sale) or NONE."""
    conditions = _sales_filters(date_from, date_to, status, q, plan, validity, channel, country, discount_code)
    order_by = _sales_order_by(sort, direction)
    has_cost = Order.cost_amount.isnot(None)

    count, selling_total, selling_with_cost, cost_total, commission_total, discount_total, discounted_orders = (await db.execute(
        _sales_joins(select(
            func.count(Order.id),
            func.coalesce(func.sum(Order.total_amount), 0),
            func.coalesce(func.sum(Order.total_amount).filter(has_cost), 0),
            func.coalesce(func.sum(Order.cost_amount), 0),
            func.coalesce(func.sum(Order.reseller_commission_amount), 0),
            func.coalesce(func.sum(Order.discount_amount), 0),
            func.count(Order.id).filter(Order.discount_code_id.isnot(None)),
        ).select_from(Order)).where(*conditions)
    )).one()

    rows = (await db.execute(
        _sales_joins(select(Order, Product, Country.iso2, User, DiscountCode.code).select_from(Order))
        .where(*conditions).order_by(*order_by).limit(limit).offset(offset)
    )).all()

    cost_total = Decimal(str(cost_total))
    profit_total = Decimal(str(selling_with_cost)) - cost_total
    commission_total = Decimal(str(commission_total))
    discount_total = Decimal(str(discount_total))
    return {
        "currency": settings.BASE_CURRENCY,
        "totals": {
            "orders": count,
            "selling_price": _cents(selling_total),
            "cost": _cents(cost_total),
            "profit": _cents(profit_total),
            "profit_pct": _cents(profit_total / cost_total * 100) if cost_total else None,
            "merchant_commission": _cents(commission_total),
            "net_profit": _cents(profit_total - commission_total),
            # Revenue given away, and the list price it came off.
            "discount": _cents(discount_total),
            "discounted_orders": discounted_orders,
            "list_price": _cents(Decimal(str(selling_total)) + discount_total),
        },
        "rows": [_sales_row(*row) for row in rows],
        "limit": limit,
        "offset": offset,
    }


def _money_group(n, selling, selling_with_cost, cost, commission, discount=0) -> dict:
    profit = Decimal(str(selling_with_cost)) - Decimal(str(cost))
    cost = Decimal(str(cost))
    return {
        "orders": n,
        "selling_price": _cents(selling),
        "cost": _cents(cost),
        "profit": _cents(profit),
        "profit_pct": _cents(profit / cost * 100) if cost else None,
        "merchant_commission": _cents(commission),
        "net_profit": _cents(profit - Decimal(str(commission))),
        "discount": _cents(discount),
    }


@router.get("/reports/sales/breakdown", dependencies=[Depends(require_admin)])
async def sales_breakdown(
    date_from: Optional[Date] = None,
    date_to: Optional[Date] = None,
    status: str = "COMPLETED",
    q: Optional[str] = None,
    plan: Optional[str] = None,
    validity: Optional[int] = None,
    channel: Optional[str] = None,
    country: Optional[str] = None,
    discount_code: Optional[str] = None,
    db: AsyncSession = Depends(get_db)
):
    """The same filtered sales grouped by UTC day, by bundle (data size +
    validity), by country and by discount code - for spotting which days,
    packages and campaigns earn."""
    conditions = _sales_filters(date_from, date_to, status, q, plan, validity, channel, country, discount_code)
    money = (
        func.count(Order.id),
        func.coalesce(func.sum(Order.total_amount), 0),
        func.coalesce(func.sum(Order.total_amount).filter(Order.cost_amount.isnot(None)), 0),
        func.coalesce(func.sum(Order.cost_amount), 0),
        func.coalesce(func.sum(Order.reseller_commission_amount), 0),
        func.coalesce(func.sum(Order.discount_amount), 0),
    )

    day = func.date(func.timezone("UTC", Order.created_at))
    daily = (await db.execute(
        _sales_joins(select(day, *money).select_from(Order)).where(*conditions).group_by(day).order_by(day.desc())
    )).all()

    bundles = (await db.execute(
        _sales_joins(select(Product.is_unlimited, Product.data_amount_gb, Product.validity_days, *money).select_from(Order))
        .where(*conditions)
        .group_by(Product.is_unlimited, Product.data_amount_gb, Product.validity_days)
    )).all()

    countries = (await db.execute(
        _sales_joins(select(Country.iso2, Country.name_en, *money).select_from(Order))
        .where(*conditions).group_by(Country.iso2, Country.name_en)
        .order_by(func.sum(Order.total_amount).desc()).limit(50)
    )).all()

    # Per-campaign performance: what each code sold and what it gave away.
    by_code_rows = (await db.execute(
        _sales_joins(select(DiscountCode.code, *money).select_from(Order))
        .where(*conditions, Order.discount_code_id.isnot(None))
        .group_by(DiscountCode.code)
        .order_by(func.sum(Order.total_amount).desc())
    )).all()

    validity_options = (await db.execute(
        select(Product.validity_days).where(Product.is_active == True).distinct().order_by(Product.validity_days)
    )).scalars().all()

    code_options = (await db.execute(
        select(DiscountCode.code).order_by(DiscountCode.created_at.desc()).limit(200)
    )).scalars().all()

    by_bundle = []
    for is_unlimited, gb, days, *m in bundles:
        size = "Unlimited" if is_unlimited else f"{Decimal(str(gb)).normalize():f} GB"
        by_bundle.append({"plan": f"{size} · {days} days", "is_unlimited": bool(is_unlimited),
                          "data_gb": None if is_unlimited else str(gb), "validity_days": days, **_money_group(*m)})
    by_bundle.sort(key=lambda b: Decimal(b["selling_price"]), reverse=True)

    return {
        "currency": settings.BASE_CURRENCY,
        "daily": [{"day": d.isoformat(), **_money_group(*m)} for d, *m in daily],
        "by_bundle": by_bundle,
        "by_country": [{"country_iso2": iso2, "country": name, **_money_group(*m)} for iso2, name, *m in countries],
        "by_discount_code": [{"code": code, **_money_group(*m)} for code, *m in by_code_rows],
        "validity_options": validity_options,
        "discount_code_options": code_options,
    }


@router.get("/reports/sales.csv", dependencies=[Depends(require_admin)])
async def sales_report_csv(
    date_from: Optional[Date] = None,
    date_to: Optional[Date] = None,
    status: str = "COMPLETED",
    q: Optional[str] = None,
    plan: Optional[str] = None,
    validity: Optional[int] = None,
    channel: Optional[str] = None,
    country: Optional[str] = None,
    discount_code: Optional[str] = None,
    sort: str = "date",
    direction: str = Query("desc", pattern="^(asc|desc)$"),
    db: AsyncSession = Depends(get_db)
):
    conditions = _sales_filters(date_from, date_to, status, q, plan, validity, channel, country, discount_code)
    rows = (await db.execute(
        _sales_joins(select(Order, Product, Country.iso2, User, DiscountCode.code).select_from(Order))
        .where(*conditions).order_by(*_sales_order_by(sort, direction)).limit(50000)
    )).all()

    currency = settings.BASE_CURRENCY
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Order no", "Date (UTC)", "Status", "Channel", "Payment", "Buyer", "Buyer email", "Product", "Plan", "Country",
        f"Base cost ({currency})", f"List price ({currency})", "Discount code", f"Discount ({currency})",
        f"Selling price ({currency})", f"Profit ({currency})", "Profit %",
        f"Merchant commission ({currency})", f"Net profit ({currency})",
    ])
    for row in rows:
        r = _sales_row(*row)
        writer.writerow([
            r["order_no"], r["created_at"], r["status"], r["channel"], r["payment_method"],
            r["buyer"]["username"], r["buyer"]["email"], r["product"], r["plan"], r["country_iso2"],
            r["cost"], r["list_price"], r["discount_code"] or "", r["discount"],
            r["selling_price"], r["profit"], r["profit_pct"], r["merchant_commission"], r["net_profit"],
        ])

    filename = f"triptel-sales-{date_from or 'start'}-to-{date_to or 'now'}.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Super Admin: Staff Management ---
@router.post("/users", dependencies=[Depends(require_super_admin)])
async def create_staff_account(
    req: StaffAccountCreateRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    # This endpoint is for staff accounts specifically - MERCHANT and USER
    # already have their own proper flows (self-registration, then the
    # merchant application review queue). Creating those roles directly
    # here would bypass that review process.
    if req.role not in (UserRole.ADMIN, UserRole.SUPER_ADMIN):
        raise HTTPException(status_code=400, detail="This endpoint only creates ADMIN or SUPER_ADMIN staff accounts")

    existing = await db.execute(select(User).where((User.email == req.email) | (User.username == req.username)))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email or username already exists")

    user = User(
        email=req.email,
        username=req.username,
        hashed_password=get_password_hash(req.password),
        role=req.role,
        status=UserStatus.ACTIVE,
        full_name=req.full_name
    )
    db.add(user)
    await db.flush()
    await LedgerService.ensure_wallets_for_user(db, user.id, user.role)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="CREATE_STAFF_ACCOUNT",
        after_state={"user_id": user.id, "email": user.email, "role": user.role.value},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "user_id": user.id, "email": user.email, "role": user.role.value}

@router.get("/users", dependencies=[Depends(require_super_admin)])
async def get_all_users(limit: int = 100, q: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    query = select(User)
    if q:
        # Without this only the newest `limit` users are reachable, so an
        # older account couldn't be found to promote or make a reseller.
        query = query.where(User.username.ilike(f"%{q}%") | User.email.ilike(f"%{q}%"))
    res = await db.execute(query.order_by(User.created_at.desc()).limit(limit))
    users = res.scalars().all()
    return [
        {
            "id": u.id,
            "username": u.username,
            "email": u.email,
            "role": u.role.value,
            "status": u.status.value,
            "is_active": u.status == UserStatus.ACTIVE,
            "created_at": u.created_at
        }
        for u in users
    ]

class MakeResellerRequest(BaseModel):
    business_name: str
    contact_phone: str
    commission_rate_pct: Optional[float] = None


@router.post("/users/{user_id}/make-reseller", dependencies=[Depends(require_super_admin)])
async def make_user_reseller(
    user_id: str,
    req: MakeResellerRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    """Makes an existing account an approved reseller in one step, for a
    partner onboarded directly by us rather than through the /reseller
    application form. Same end state as apply + approve: an APPROVED
    MerchantProfile, the MERCHANT role, and a commission wallet - after
    which a Partner API key can be issued from the Merchants tab."""
    res = await db.execute(select(User).where(User.id == user_id))
    u = res.scalar_one_or_none()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    if u.role in (UserRole.ADMIN, UserRole.SUPER_ADMIN):
        raise HTTPException(status_code=400, detail="Staff accounts can't be made resellers")
    if not req.business_name.strip() or not req.contact_phone.strip():
        raise HTTPException(status_code=400, detail="Business name and contact phone are required")
    if req.commission_rate_pct is not None and not (0 <= req.commission_rate_pct <= 100):
        raise HTTPException(status_code=400, detail="Commission rate must be between 0 and 100")

    m_res = await db.execute(select(MerchantProfile).where(MerchantProfile.user_id == u.id))
    merchant = m_res.scalar_one_or_none()
    if merchant and merchant.status == MerchantStatus.APPROVED and u.role == UserRole.MERCHANT:
        raise HTTPException(status_code=400, detail="This user is already an approved reseller")

    before = {"role": u.role.value, "merchant_status": merchant.status.value if merchant else None}
    if not merchant:
        merchant = MerchantProfile(user_id=u.id, business_name=req.business_name.strip(), contact_phone=req.contact_phone.strip())
        db.add(merchant)
    else:
        # An earlier pending/rejected/suspended application is approved in
        # place - user_id is unique, so a second profile can't be created.
        merchant.business_name = req.business_name.strip()
        merchant.contact_phone = req.contact_phone.strip()
        merchant.rejection_reason = None
    merchant.status = MerchantStatus.APPROVED
    merchant.reviewed_by_id = admin_user.id
    if req.commission_rate_pct is not None:
        merchant.commission_rate_pct = Decimal(str(req.commission_rate_pct))

    u.role = UserRole.MERCHANT
    await LedgerService.ensure_wallets_for_user(db, u.id, UserRole.MERCHANT)
    await db.flush()

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="MAKE_RESELLER", before_state=before,
        after_state={"user_id": u.id, "merchant_id": merchant.id, "business": merchant.business_name},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "merchant_id": merchant.id, "message": "User is now an approved reseller"}


@router.put("/users/{user_id}/role", dependencies=[Depends(require_super_admin)])
async def update_user_role(
    user_id: str,
    req: UserRoleUpdateRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(User).where(User.id == user_id))
    u = res.scalar_one_or_none()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")

    before = {"role": u.role.value}
    u.role = req.role
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_USER_ROLE", before_state=before, after_state={"user_id": u.id, "new_role": req.role.value},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success"}

@router.put("/users/{user_id}/status", dependencies=[Depends(require_super_admin)])
async def update_user_status(
    user_id: str,
    req: UserStatusUpdateRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(User).where(User.id == user_id))
    u = res.scalar_one_or_none()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    if u.id == admin_user.id:
        raise HTTPException(status_code=400, detail="Cannot change your own account status")

    before = {"status": u.status.value}
    u.status = UserStatus.ACTIVE if req.is_active else UserStatus.SUSPENDED
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_USER_STATUS", before_state=before, after_state={"user_id": u.id, "status": u.status.value},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success"}


# --- KYC Review (Super Admin + Admin; NOT Merchant/User, who submit their
# own via /kyc/submit and never see this queue) ---
KYC_UPLOAD_DIR = Path(settings.KYC_UPLOADS_DIR)


@router.get("/kyc/queue", dependencies=[Depends(require_admin)])
async def get_kyc_queue(db: AsyncSession = Depends(get_db)):
    res = await db.execute(
        select(KYCSubmission, User).join(User, KYCSubmission.user_id == User.id)
        .order_by(KYCSubmission.submitted_at.desc())
    )
    return [
        {
            "id": s.id,
            "user_id": u.id,
            "username": u.username,
            "email": u.email,
            "nid_number": s.nid_number,
            "document_type": s.document_type.value,
            "status": s.status.value,
            "rejection_reason": s.rejection_reason,
            "has_back_document": s.document_back_filename is not None,
            "submitted_at": s.submitted_at,
        }
        for s, u in res.all()
    ]


@router.get("/kyc/{submission_id}/document/{side}", dependencies=[Depends(require_admin)])
async def get_kyc_document(submission_id: str, side: str, db: AsyncSession = Depends(get_db)):
    if side not in ("front", "back"):
        raise HTTPException(status_code=400, detail="side must be 'front' or 'back'")

    res = await db.execute(select(KYCSubmission).where(KYCSubmission.id == submission_id))
    submission = res.scalar_one_or_none()
    if not submission:
        raise HTTPException(status_code=404, detail="KYC submission not found")

    filename = submission.document_front_filename if side == "front" else submission.document_back_filename
    if not filename:
        raise HTTPException(status_code=404, detail=f"No {side} document on this submission")

    path = KYC_UPLOAD_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="Document file missing from storage")
    return FileResponse(path)


@router.post("/kyc/{submission_id}/approve", dependencies=[Depends(require_admin)])
async def approve_kyc(
    submission_id: str,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(KYCSubmission).where(KYCSubmission.id == submission_id))
    submission = res.scalar_one_or_none()
    if not submission:
        raise HTTPException(status_code=404, detail="KYC submission not found")
    if submission.status != KYCStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"Submission already {submission.status.value.lower()}")

    submission.status = KYCStatus.APPROVED
    submission.reviewed_by_id = admin_user.id
    submission.reviewed_at = datetime.now(timezone.utc)

    user_res = await db.execute(select(User).where(User.id == submission.user_id))
    user = user_res.scalar_one_or_none()
    if user:
        user.is_kyc_verified = True

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="APPROVE_KYC", after_state={"submission_id": submission.id, "user_id": submission.user_id},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success"}


@router.post("/kyc/{submission_id}/reject", dependencies=[Depends(require_admin)])
async def reject_kyc(
    submission_id: str,
    request: Request,
    reason: Optional[str] = None,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(KYCSubmission).where(KYCSubmission.id == submission_id))
    submission = res.scalar_one_or_none()
    if not submission:
        raise HTTPException(status_code=404, detail="KYC submission not found")
    if submission.status != KYCStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"Submission already {submission.status.value.lower()}")

    submission.status = KYCStatus.REJECTED
    submission.rejection_reason = reason
    submission.reviewed_by_id = admin_user.id
    submission.reviewed_at = datetime.now(timezone.utc)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="REJECT_KYC", after_state={"submission_id": submission.id, "reason": reason},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success"}


# --- Withdrawals (Admin + Super Admin review; the settings behind them are
# Super-Admin-only to change, matching topup-limits) ---
WITHDRAWAL_UPLOAD_DIR = Path(settings.WITHDRAWAL_UPLOADS_DIR)
WITHDRAWAL_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

WITHDRAWAL_PROOF_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "application/pdf": ".pdf"}
MAX_WITHDRAWAL_PROOF_BYTES = 5 * 1024 * 1024


class WithdrawalSettingsRequest(BaseModel):
    min_amount: Decimal = Field(..., gt=0)
    max_amount: Decimal = Field(..., gt=0)
    fee_type: str = "flat"
    fee_value: Decimal = Field(Decimal("0"), ge=0)
    payout_currency: str = "BDT"
    processing_time: str = "1-3 business days"
    is_enabled: bool = True


@router.get("/withdrawal-settings", dependencies=[Depends(require_admin)])
async def get_withdrawal_settings_endpoint(db: AsyncSession = Depends(get_db)):
    cfg = await withdrawal_settings_svc.get_withdrawal_settings(db)
    return {
        **withdrawal_settings_svc.serialize(cfg),
        "fee_types": list(withdrawal_settings_svc.FEE_TYPES),
        "payout_currencies": list(withdrawal_settings_svc.PAYOUT_CURRENCIES),
        "base_currency": settings.BASE_CURRENCY,
    }


@router.put("/withdrawal-settings", dependencies=[Depends(require_super_admin)])
async def update_withdrawal_settings(
    req: WithdrawalSettingsRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    try:
        change = await withdrawal_settings_svc.set_withdrawal_settings(db, req.model_dump(), admin_user.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_WITHDRAWAL_SETTINGS",
        before_state=change["before"], after_state=change["after"],
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return change["after"]


@router.get("/withdrawals", dependencies=[Depends(require_admin)])
async def list_withdrawals(
    status: Optional[str] = None,
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db)
):
    query = (
        select(WithdrawalRequest, User)
        .join(User, WithdrawalRequest.user_id == User.id)
        .order_by(WithdrawalRequest.created_at.desc())
        .limit(limit)
    )
    if status:
        try:
            query = query.where(WithdrawalRequest.status == WithdrawalStatus(status.upper()))
        except ValueError:
            raise HTTPException(status_code=400, detail="Unknown withdrawal status")
    res = await db.execute(query)
    return [withdrawal_svc.serialize(w, include_user=u) for w, u in res.all()]


@router.get("/withdrawals/{withdrawal_id}/proof", dependencies=[Depends(require_admin)])
async def get_withdrawal_proof(withdrawal_id: str, db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(WithdrawalRequest).where(WithdrawalRequest.id == withdrawal_id))
    withdrawal = res.scalar_one_or_none()
    if not withdrawal or not withdrawal.proof_filename:
        raise HTTPException(status_code=404, detail="No payment proof on this withdrawal")
    path = WITHDRAWAL_UPLOAD_DIR / withdrawal.proof_filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="Proof file missing from storage")
    return FileResponse(path)


@router.post("/withdrawals/{withdrawal_id}/approve", dependencies=[Depends(require_admin)])
async def approve_withdrawal(
    withdrawal_id: str,
    request: Request,
    payment_reference: str = Form(...),
    proof: UploadFile = File(...),
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    """Marks a payout sent. The proof screenshot and the reference are both
    required: this is the only record that the money actually left, and the
    conversion rate is frozen onto the request at this moment."""
    res = await db.execute(select(WithdrawalRequest).where(WithdrawalRequest.id == withdrawal_id))
    withdrawal = res.scalar_one_or_none()
    if not withdrawal:
        raise HTTPException(status_code=404, detail="Withdrawal not found")

    ext = WITHDRAWAL_PROOF_TYPES.get(proof.content_type)
    if not ext:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {proof.content_type}")
    contents = await proof.read()
    if len(contents) > MAX_WITHDRAWAL_PROOF_BYTES:
        raise HTTPException(status_code=400, detail="File too large (max 5MB)")
    proof_filename = f"{uuid.uuid4().hex}{ext}"

    try:
        await withdrawal_svc.approve_withdrawal(db, withdrawal, admin_user, payment_reference, proof_filename)
    except withdrawal_svc.WithdrawalError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Written only once the request itself is accepted, so a refused approval
    # does not litter the volume with orphan files.
    (WITHDRAWAL_UPLOAD_DIR / proof_filename).write_bytes(contents)

    user_res = await db.execute(select(User).where(User.id == withdrawal.user_id))
    user = user_res.scalar_one()
    payload = withdrawal_svc.email_payload(withdrawal, user)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="APPROVE_WITHDRAWAL",
        after_state={
            "withdrawal_id": withdrawal.id, "reference_no": withdrawal.reference_no,
            "user_id": withdrawal.user_id, "amount": str(withdrawal.amount),
            "payout_amount": str(withdrawal.payout_amount), "payout_currency": withdrawal.payout_currency,
            "conversion_rate": str(withdrawal.conversion_rate), "payment_reference": withdrawal.payment_reference,
        },
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()

    cfg = await withdrawal_settings_svc.get_withdrawal_settings(db)
    admin_copy_to = await EmailService.finance_notice_address(db)
    # The client asked for the receipt to reach the user and the admin.
    asyncio.create_task(withdrawal_svc.send_email_background(
        "paid", user.email, payload, {"processing_time": cfg["processing_time"]}
    ))
    asyncio.create_task(withdrawal_svc.send_email_background(
        "paid", admin_copy_to, payload, {"processing_time": cfg["processing_time"], "for_admin": True}
    ))
    return withdrawal_svc.serialize(withdrawal, include_user=user)


@router.post("/withdrawals/{withdrawal_id}/reject", dependencies=[Depends(require_admin)])
async def reject_withdrawal(
    withdrawal_id: str,
    request: Request,
    reason: Optional[str] = None,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    res = await db.execute(select(WithdrawalRequest).where(WithdrawalRequest.id == withdrawal_id))
    withdrawal = res.scalar_one_or_none()
    if not withdrawal:
        raise HTTPException(status_code=404, detail="Withdrawal not found")

    try:
        await withdrawal_svc.reject_withdrawal(db, withdrawal, admin_user, reason)
    except withdrawal_svc.WithdrawalError as e:
        raise HTTPException(status_code=400, detail=str(e))

    user_res = await db.execute(select(User).where(User.id == withdrawal.user_id))
    user = user_res.scalar_one()
    payload = withdrawal_svc.email_payload(withdrawal, user)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="REJECT_WITHDRAWAL",
        after_state={
            "withdrawal_id": withdrawal.id, "reference_no": withdrawal.reference_no,
            "user_id": withdrawal.user_id, "amount_returned": str(withdrawal.amount), "reason": reason,
        },
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()

    asyncio.create_task(withdrawal_svc.send_email_background("rejected", user.email, payload, {"reason": reason}))
    return withdrawal_svc.serialize(withdrawal, include_user=user)


# --- Discount codes (Admin + Super Admin; the usage report is what makes a
# campaign judgeable, so it ships with the CRUD rather than after it) ---

class DiscountCodeRequest(BaseModel):
    code: str = Field(..., min_length=3, max_length=40)
    description: Optional[str] = None
    discount_type: DiscountType = DiscountType.PERCENT
    value: Decimal = Field(..., gt=0)
    max_discount_amount: Optional[Decimal] = Field(None, gt=0)
    min_order_amount: Optional[Decimal] = Field(None, ge=0)
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    max_uses: Optional[int] = Field(None, ge=1)
    max_uses_per_user: Optional[int] = Field(None, ge=1)
    first_order_only: bool = False
    scope: DiscountScope = DiscountScope.ALL
    country_id: Optional[int] = None
    product_id: Optional[str] = None
    is_active: bool = True


def _validate_discount_request(req: "DiscountCodeRequest") -> None:
    if req.discount_type == DiscountType.PERCENT and req.value > 100:
        raise HTTPException(status_code=400, detail="A percentage discount cannot exceed 100%")
    if req.starts_at and req.ends_at and req.ends_at <= req.starts_at:
        raise HTTPException(status_code=400, detail="The end date must be after the start date")
    if req.scope == DiscountScope.COUNTRY and not req.country_id:
        raise HTTPException(status_code=400, detail="Choose the destination this code applies to")
    if req.scope == DiscountScope.PRODUCT and not req.product_id:
        raise HTTPException(status_code=400, detail="Choose the package this code applies to")


async def _discount_usage(db: AsyncSession, code_ids: List[str]) -> dict:
    """Uses, discount given and revenue kept, per code - counted the same way
    discount_svc counts them, so the admin figures match what checkout
    enforces."""
    if not code_ids:
        return {}
    now = datetime.now(timezone.utc)
    rows = (await db.execute(
        select(
            DiscountRedemption.discount_code_id,
            func.count(DiscountRedemption.id),
            func.coalesce(func.sum(DiscountRedemption.discount_amount), 0),
            func.coalesce(func.sum(Order.total_amount), 0),
        )
        .join(Order, DiscountRedemption.order_id == Order.id)
        .where(
            DiscountRedemption.discount_code_id.in_(code_ids),
            discount_svc._counted_orders_clause(now),
        )
        .group_by(DiscountRedemption.discount_code_id)
    )).all()
    return {code_id: (n, Decimal(str(given)), Decimal(str(revenue))) for code_id, n, given, revenue in rows}


@router.get("/discounts", dependencies=[Depends(require_admin)])
async def list_discount_codes(db: AsyncSession = Depends(get_db)):
    codes = (await db.execute(select(DiscountCode).order_by(DiscountCode.created_at.desc()))).scalars().all()
    usage = await _discount_usage(db, [c.id for c in codes])
    return [
        discount_svc.serialize(
            c,
            total_uses=usage.get(c.id, (0, Decimal("0"), Decimal("0")))[0],
            given=usage.get(c.id, (0, Decimal("0"), Decimal("0")))[1],
            revenue=usage.get(c.id, (0, Decimal("0"), Decimal("0")))[2],
        )
        for c in codes
    ]


@router.post("/discounts", dependencies=[Depends(require_admin)])
async def create_discount_code(
    req: DiscountCodeRequest,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    _validate_discount_request(req)
    code_str = discount_svc.normalize_code(req.code)
    if await discount_svc.find_code(db, code_str):
        raise HTTPException(status_code=400, detail="That code already exists")

    code = DiscountCode(
        code=code_str,
        description=req.description,
        discount_type=req.discount_type,
        value=req.value,
        max_discount_amount=req.max_discount_amount,
        min_order_amount=req.min_order_amount,
        starts_at=req.starts_at,
        ends_at=req.ends_at,
        max_uses=req.max_uses,
        max_uses_per_user=req.max_uses_per_user,
        first_order_only=req.first_order_only,
        scope=req.scope,
        country_id=req.country_id if req.scope == DiscountScope.COUNTRY else None,
        product_id=req.product_id if req.scope == DiscountScope.PRODUCT else None,
        is_active=req.is_active,
        created_by_id=admin_user.id,
    )
    db.add(code)
    await db.flush()

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="CREATE_DISCOUNT_CODE",
        after_state={"code": code.code, "type": code.discount_type.value, "value": str(code.value)},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    await db.refresh(code)
    return discount_svc.serialize(code)


@router.put("/discounts/{code_id}", dependencies=[Depends(require_admin)])
async def update_discount_code(
    code_id: str,
    req: DiscountCodeRequest,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    code = (await db.execute(select(DiscountCode).where(DiscountCode.id == code_id))).scalar_one_or_none()
    if not code:
        raise HTTPException(status_code=404, detail="Discount code not found")
    _validate_discount_request(req)

    new_code = discount_svc.normalize_code(req.code)
    if new_code != code.code:
        clash = await discount_svc.find_code(db, new_code)
        if clash and clash.id != code.id:
            raise HTTPException(status_code=400, detail="That code already exists")

    before = {"code": code.code, "value": str(code.value), "is_active": code.is_active}
    # Orders already placed keep the discount they were given: only the code's
    # future behaviour changes here, never a past redemption.
    code.code = new_code
    code.description = req.description
    code.discount_type = req.discount_type
    code.value = req.value
    code.max_discount_amount = req.max_discount_amount
    code.min_order_amount = req.min_order_amount
    code.starts_at = req.starts_at
    code.ends_at = req.ends_at
    code.max_uses = req.max_uses
    code.max_uses_per_user = req.max_uses_per_user
    code.first_order_only = req.first_order_only
    code.scope = req.scope
    code.country_id = req.country_id if req.scope == DiscountScope.COUNTRY else None
    code.product_id = req.product_id if req.scope == DiscountScope.PRODUCT else None
    code.is_active = req.is_active

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_DISCOUNT_CODE", before_state=before,
        after_state={"code": code.code, "value": str(code.value), "is_active": code.is_active},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    await db.refresh(code)
    return discount_svc.serialize(code)


@router.delete("/discounts/{code_id}", dependencies=[Depends(require_admin)])
async def delete_discount_code(
    code_id: str,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    """Only ever deletes a code nobody used. A used code is deactivated
    instead, because deleting it would cut the link from those orders to the
    campaign that discounted them."""
    code = (await db.execute(select(DiscountCode).where(DiscountCode.id == code_id))).scalar_one_or_none()
    if not code:
        raise HTTPException(status_code=404, detail="Discount code not found")

    used = (await db.execute(
        select(func.count(DiscountRedemption.id)).where(DiscountRedemption.discount_code_id == code.id)
    )).scalar() or 0

    action = "DELETE_DISCOUNT_CODE"
    if used:
        code.is_active = False
        action = "DEACTIVATE_USED_DISCOUNT_CODE"
    else:
        await db.delete(code)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action=action, after_state={"code": code.code, "redemptions": used},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {
        "status": "success",
        "deleted": not used,
        "message": (
            f"{code.code} has been used {used} time(s), so it was switched off rather than deleted."
            if used else f"{code.code} deleted."
        ),
    }


@router.get("/discounts/{code_id}/redemptions", dependencies=[Depends(require_admin)])
async def list_discount_redemptions(
    code_id: str,
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db)
):
    rows = (await db.execute(
        select(DiscountRedemption, Order, User)
        .join(Order, DiscountRedemption.order_id == Order.id)
        .join(User, DiscountRedemption.user_id == User.id)
        .where(DiscountRedemption.discount_code_id == code_id)
        .order_by(DiscountRedemption.created_at.desc())
        .limit(limit)
    )).all()
    return [
        {
            "id": r.id,
            "order_id": o.id,
            "order_no": o.order_no,
            "order_status": o.status.value,
            "username": u.username,
            "email": u.email,
            "discount_amount": str(r.discount_amount),
            "paid_amount": str(o.total_amount),
            "created_at": r.created_at,
        }
        for r, o, u in rows
    ]


# --- Referral programme (Admin + Super Admin can see it; only a Super Admin
# changes the amounts, matching the other money settings) ---

class ReferralEventAmounts(BaseModel):
    referrer: Decimal = Field(Decimal("0"), ge=0)
    referred: Decimal = Field(Decimal("0"), ge=0)
    enabled: bool = False


class ReferralSettingsRequest(BaseModel):
    is_enabled: bool = False
    events: dict[str, ReferralEventAmounts] = {}
    max_rewarded_referrals: Optional[int] = Field(None, ge=1)


@router.get("/referral-settings", dependencies=[Depends(require_admin)])
async def get_referral_settings_endpoint(db: AsyncSession = Depends(get_db)):
    cfg = await referral_settings_svc.get_referral_settings(db)
    return {
        **referral_settings_svc.serialize(cfg),
        "event_labels": referral_settings_svc.EVENT_LABELS,
        "base_currency": settings.BASE_CURRENCY,
        "max_reward": str(referral_settings_svc.ABSOLUTE_MAX_REWARD),
    }


@router.put("/referral-settings", dependencies=[Depends(require_super_admin)])
async def update_referral_settings(
    req: ReferralSettingsRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    payload = {
        "is_enabled": req.is_enabled,
        "events": {k: v.model_dump() for k, v in req.events.items()},
        "max_rewarded_referrals": req.max_rewarded_referrals,
    }
    try:
        change = await referral_settings_svc.set_referral_settings(db, payload, admin_user.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_REFERRAL_SETTINGS",
        before_state=change["before"], after_state=change["after"],
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return change["after"]


@router.get("/referrals", dependencies=[Depends(require_admin)])
async def referral_report(
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db)
):
    """Who is bringing people in, what it cost in promo credit, and how much
    of that credit is still an outstanding liability."""
    referrer = aliased(User)
    referred = aliased(User)

    rows = (await db.execute(
        select(ReferralReward, referrer.username, referred.username)
        .join(referrer, ReferralReward.referrer_id == referrer.id)
        .join(referred, ReferralReward.referred_id == referred.id)
        .order_by(ReferralReward.created_at.desc())
        .limit(limit)
    )).all()

    granted = ReferralReward.status == ReferralRewardStatus.GRANTED
    totals = (await db.execute(
        select(
            func.count(ReferralReward.id),
            func.coalesce(func.sum(ReferralReward.referrer_amount).filter(granted), 0),
            func.coalesce(func.sum(ReferralReward.referred_amount).filter(granted), 0),
            func.count(ReferralReward.id).filter(ReferralReward.status == ReferralRewardStatus.REVERSED),
        )
    )).one()

    # Top referrers by credit earned, ignoring reversed rewards.
    leaders = (await db.execute(
        select(
            referrer.username,
            func.count(func.distinct(ReferralReward.referred_id)),
            func.coalesce(func.sum(ReferralReward.referrer_amount), 0),
        )
        .join(referrer, ReferralReward.referrer_id == referrer.id)
        .where(granted)
        .group_by(referrer.username)
        .order_by(func.sum(ReferralReward.referrer_amount).desc())
        .limit(20)
    )).all()

    # Promo credit still sitting in REWARD wallets - what we owe in eSIMs, not
    # in cash, since it can never be withdrawn.
    outstanding = (await db.execute(
        select(func.coalesce(func.sum(Wallet.balance), 0)).where(Wallet.wallet_type == WalletType.REWARD)
    )).scalar() or 0

    # Signed up with a code but nothing granted yet (the programme was off, or
    # the event they qualify for isn't configured).
    referred_users = (await db.execute(
        select(func.count(User.id)).where(User.referred_by_id.isnot(None))
    )).scalar() or 0

    return {
        "currency": settings.BASE_CURRENCY,
        "totals": {
            "rewards": totals[0],
            "paid_to_referrers": _cents(Decimal(str(totals[1]))),
            "paid_to_referred": _cents(Decimal(str(totals[2]))),
            "total_granted": _cents(Decimal(str(totals[1])) + Decimal(str(totals[2]))),
            "reversed": totals[3],
            "referred_users": referred_users,
            "promo_credit_outstanding": _cents(Decimal(str(outstanding))),
        },
        "leaders": [
            {"username": name, "referrals": n, "earned": _cents(Decimal(str(amount)))}
            for name, n, amount in leaders
        ],
        "rewards": [
            {
                "id": r.id,
                "event": r.event.value,
                "referrer": referrer_name,
                "referred": referred_name,
                "referrer_amount": _cents(Decimal(str(r.referrer_amount))),
                "referred_amount": _cents(Decimal(str(r.referred_amount))),
                "status": r.status.value,
                "order_id": r.order_id,
                "reversal_reason": r.reversal_reason,
                "created_at": r.created_at,
            }
            for r, referrer_name, referred_name in rows
        ],
    }


# --- Agents (Admin + Super Admin approve and map; only a Super Admin sets a
# commission rate, matching the merchant-commission gate) ---

class AgentCommissionRequest(BaseModel):
    rate_pct: Decimal = Field(..., ge=0, le=agent_svc.MAX_AGENT_COMMISSION_PCT)


class MerchantAgentRequest(BaseModel):
    # Null clears the mapping; otherwise an agent's code or user id.
    agent_code: Optional[str] = None
    agent_user_id: Optional[str] = None


@router.get("/agents", dependencies=[Depends(require_admin)])
async def list_agents(status: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    query = (
        select(AgentProfile, User).join(User, AgentProfile.user_id == User.id)
        .order_by(AgentProfile.created_at.desc())
    )
    if status:
        try:
            query = query.where(AgentProfile.status == AgentStatus(status.upper()))
        except ValueError:
            raise HTTPException(status_code=400, detail="Unknown agent status")

    rows = (await db.execute(query)).all()
    completed = Order.status == OrderStatus.COMPLETED
    out = []
    for profile, user in rows:
        earned = (await db.execute(
            select(
                func.count(Order.id).filter(completed),
                func.coalesce(func.sum(Order.agent_commission_amount).filter(completed), 0),
            ).where(Order.agent_id == user.id)
        )).one()
        out.append(agent_svc.serialize(
            profile, user,
            merchants=await agent_svc.merchant_count(db, user.id),
            stats={"orders": earned[0], "commission_earned": _cents(Decimal(str(earned[1])))},
        ))
    return out


@router.get("/agents/margin-check", dependencies=[Depends(require_admin)])
async def agent_margin_check(
    merchant_pct: Decimal = Query(Decimal("5.00"), ge=0),
    agent_pct: Decimal = Query(Decimal("2.00"), ge=0),
    db: AsyncSession = Depends(get_db)
):
    """What is left of a sale after both commissions. Both are percentages of
    the selling price (the client's rule for agents), so a pair of rates can
    add up to more than the margin - this is what warns before that happens."""
    return await agent_svc.margin_check(db, merchant_pct, agent_pct)


@router.post("/agents/{profile_id}/approve", dependencies=[Depends(require_admin)])
async def approve_agent(
    profile_id: str,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    profile = (await db.execute(select(AgentProfile).where(AgentProfile.id == profile_id))).scalar_one_or_none()
    if not profile:
        raise HTTPException(status_code=404, detail="Agent application not found")
    if profile.status == AgentStatus.APPROVED:
        raise HTTPException(status_code=400, detail="This agent is already approved")

    profile.status = AgentStatus.APPROVED
    profile.rejection_reason = None
    profile.reviewed_by_id = admin_user.id
    profile.reviewed_at = datetime.now(timezone.utc)

    user = (await db.execute(select(User).where(User.id == profile.user_id))).scalar_one_or_none()
    if user:
        # A merchant stays a MERCHANT: the agent portal is gated on the
        # approved profile, not the role, so both capabilities coexist.
        if user.role == UserRole.USER:
            user.role = UserRole.AGENT
        await LedgerService.ensure_commission_wallet(db, user.id)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="APPROVE_AGENT",
        after_state={"agent_id": profile.id, "user_id": profile.user_id, "company": profile.company_name,
                     "rate_pct": str(profile.commission_rate_pct)},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    if user:
        notify_svc.agent_approved(
            to=user.email, company_name=profile.company_name, agent_code=profile.agent_code,
            rate_pct=str(profile.commission_rate_pct), username=user.username,
        )
    return {"status": "success", "agent_code": profile.agent_code}


@router.post("/agents/{profile_id}/reject", dependencies=[Depends(require_admin)])
async def reject_agent(
    profile_id: str,
    request: Request,
    reason: Optional[str] = None,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    profile = (await db.execute(select(AgentProfile).where(AgentProfile.id == profile_id))).scalar_one_or_none()
    if not profile:
        raise HTTPException(status_code=404, detail="Agent application not found")

    was_approved = profile.status == AgentStatus.APPROVED
    profile.status = AgentStatus.SUSPENDED if was_approved else AgentStatus.REJECTED
    profile.rejection_reason = reason
    profile.reviewed_by_id = admin_user.id
    profile.reviewed_at = datetime.now(timezone.utc)

    # Suspending stops future commission (commission_rate_for_merchant only
    # pays an APPROVED agent) but never touches what was already earned.
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="SUSPEND_AGENT" if was_approved else "REJECT_AGENT",
        after_state={"agent_id": profile.id, "user_id": profile.user_id, "reason": reason},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "agent_status": profile.status.value}


@router.put("/agents/{profile_id}/commission", dependencies=[Depends(require_super_admin)])
async def update_agent_commission(
    profile_id: str,
    req: AgentCommissionRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    profile = (await db.execute(select(AgentProfile).where(AgentProfile.id == profile_id))).scalar_one_or_none()
    if not profile:
        raise HTTPException(status_code=404, detail="Agent not found")

    before = str(profile.commission_rate_pct)
    profile.commission_rate_pct = req.rate_pct

    # The highest merchant rate this agent's partners are on - the pair that
    # would cost the most per sale.
    worst_merchant_pct = (await db.execute(
        select(func.coalesce(func.max(MerchantProfile.commission_rate_pct), 0))
        .where(MerchantProfile.agent_id == profile.user_id)
    )).scalar() or Decimal("0")
    margin = await agent_svc.margin_check(db, Decimal(str(worst_merchant_pct)), req.rate_pct)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_AGENT_COMMISSION",
        before_state={"rate_pct": before},
        after_state={"agent_id": profile.id, "rate_pct": str(req.rate_pct), "margin": margin},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    # Saved either way - the rate is the admin's call. The warning is returned
    # so the console can show what it costs.
    return {"status": "success", "rate_pct": str(req.rate_pct), "margin": margin}


@router.put("/merchants/{merchant_id}/agent", dependencies=[Depends(require_admin)])
async def update_merchant_agent(
    merchant_id: str,
    req: MerchantAgentRequest,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    """Assigns, moves or clears a partner's agent. Past orders keep the agent
    they were paid to (it is snapshotted on the order), so this only ever
    changes who earns on sales from here on."""
    merchant = (await db.execute(select(MerchantProfile).where(MerchantProfile.id == merchant_id))).scalar_one_or_none()
    if not merchant:
        raise HTTPException(status_code=404, detail="Merchant not found")

    before = merchant.agent_id
    new_agent_id = None
    if req.agent_user_id or req.agent_code:
        if req.agent_code:
            profile = await agent_svc.find_by_code(db, req.agent_code)
        else:
            profile = (await db.execute(
                select(AgentProfile).where(AgentProfile.user_id == req.agent_user_id)
            )).scalar_one_or_none()
        if not profile:
            raise HTTPException(status_code=404, detail="No agent found for that code")
        if profile.status != AgentStatus.APPROVED:
            raise HTTPException(status_code=400, detail="That agent isn't approved")
        if profile.user_id == merchant.user_id:
            raise HTTPException(status_code=400, detail="A partner can't be their own agent")
        new_agent_id = profile.user_id

    merchant.agent_id = new_agent_id
    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_MERCHANT_AGENT",
        before_state={"agent_user_id": before},
        after_state={"merchant_id": merchant.id, "agent_user_id": new_agent_id},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()

    margin = None
    if new_agent_id:
        _, agent_pct = await agent_svc.commission_rate_for_merchant(db, merchant)
        margin = await agent_svc.margin_check(db, Decimal(str(merchant.commission_rate_pct)), agent_pct)
    return {"status": "success", "agent_user_id": new_agent_id, "margin": margin}


# --- Supplier account (Admin + Super Admin) ---
# The prepaid balance every eSIM purchase is drawn from. Worth its own card
# because an empty VivaPe account does NOT fail loudly: create-transaction
# answers HTTP 200 with a generic "Insufficient Balance." that is
# indistinguishable from an ordinary decline, so the first sign is customers
# with failed orders. Cached briefly - it is a live supplier call.
_SUPPLIER_BALANCE_CACHE: dict = {"at": 0.0, "value": None}
SUPPLIER_BALANCE_TTL = 300.0
# Under this many EUR, the console warns. Roughly a handful of eSIMs.
SUPPLIER_BALANCE_WARN_BELOW = Decimal("25.00")
# eSIM Access reports its balance in USD; same rough "a handful of eSIMs"
# floor, in that currency (display only - nothing stored).
_ESIMACCESS_BALANCE_CACHE: dict = {"at": 0.0, "value": None}


def _short_supplier_error(e) -> str:
    """One readable line for the console. A supplier outage often answers
    with a whole HTML error page (VivaPe's 503 did, and the overview card
    printed all of it): keep the message, drop the page, cap the length."""
    msg = str(e)
    page = re.search(r"<\s*(!doctype|html)", msg, re.IGNORECASE)
    if page:
        msg = msg[: page.start()].rstrip(" -:") + " (HTML error page)"
    return " ".join(msg.split())[:200]


async def _esimaccess_account(refresh: bool, db: AsyncSession) -> dict:
    import time as _time

    cache = _ESIMACCESS_BALANCE_CACHE
    if cache["value"] and not refresh and (_time.time() - cache["at"]) < SUPPLIER_BALANCE_TTL:
        return {**cache["value"], "cached": True}
    try:
        balance = await ESIMAccessAdapter.get_balance(db)
    except Exception as e:
        logger.warning("supplier_account_fetch_failed", supplier="esimaccess", error=_short_supplier_error(e))
        if cache["value"]:
            return {**cache["value"], "cached": True, "error": _short_supplier_error(e)}
        raise HTTPException(status_code=502, detail=f"Could not reach eSIM Access: {_short_supplier_error(e)}")
    payload = {
        "supplier": "esimaccess",
        "supplier_label": "eSIM Access",
        "account": None,
        "supplier_id": None,
        "balance": _cents(balance),
        "currency": "USD",
        "wallets": [],
        "low_balance": balance < SUPPLIER_BALANCE_WARN_BELOW,
        "warn_below": _cents(SUPPLIER_BALANCE_WARN_BELOW),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "cached": False,
    }
    cache.update(at=_time.time(), value=payload)
    return payload


@router.get("/supplier/account", dependencies=[Depends(require_admin)])
async def get_supplier_account(refresh: bool = False, db: AsyncSession = Depends(get_db)):
    """The balance of the supplier purchases actually draw from: VivaPe
    while any VivaPe wholesaler is enabled, otherwise eSIM Access (prod
    since the 2026-12-18 wipe - asking a disabled, down VivaPe here is what
    filled the overview with its 503 page)."""
    import time as _time

    if not await any_vivape_supplier_enabled(db):
        return await _esimaccess_account(refresh, db)

    fresh = (_time.time() - _SUPPLIER_BALANCE_CACHE["at"]) < SUPPLIER_BALANCE_TTL
    if fresh and not refresh and _SUPPLIER_BALANCE_CACHE["value"]:
        return {**_SUPPLIER_BALANCE_CACHE["value"], "cached": True}

    try:
        raw = await VivaPeAdapter.get_account_profile(db)
    except Exception as e:
        logger.warning("supplier_account_fetch_failed", supplier="vivape", error=_short_supplier_error(e))
        stale = _SUPPLIER_BALANCE_CACHE["value"]
        if stale:
            return {**stale, "cached": True, "error": _short_supplier_error(e)}
        raise HTTPException(status_code=502, detail=f"Could not reach VivaPe: {_short_supplier_error(e)}")

    data = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="The supplier returned an unexpected profile response")

    balance = Decimal(str(data.get("balance") or 0))
    payload = {
        "supplier": "vivape",
        "supplier_label": "VivaPe",
        "account": data.get("email"),
        "name": data.get("name"),
        "supplier_id": data.get("vivape_id"),
        "user_type": data.get("user_type"),
        "balance": _cents(balance),
        "currency": data.get("currency") or settings.BASE_CURRENCY,
        "wallets": [
            {
                "type": w.get("type"),
                "balance": _cents(Decimal(str(w.get("balance") or 0))),
                "currency": w.get("currency"),
                "status": w.get("status"),
            }
            for w in (data.get("wallets") or [])
            if isinstance(w, dict)
        ],
        "low_balance": balance < SUPPLIER_BALANCE_WARN_BELOW,
        "warn_below": _cents(SUPPLIER_BALANCE_WARN_BELOW),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "cached": False,
    }
    _SUPPLIER_BALANCE_CACHE.update(at=_time.time(), value=payload)
    return payload


# --- Agent bonus approvals (Admin + Super Admin) ---
# An agent's bonus is a slice of a merchant's commission, so nothing they ask
# for takes effect until it is approved here. The queue shows the merchant's
# real rate and what approving would leave them on - the merchant themselves
# never sees either figure.

class BonusDecisionRequest(BaseModel):
    note: Optional[str] = Field(None, max_length=500)


@router.get("/agent-bonus-requests", dependencies=[Depends(require_admin)])
async def list_agent_bonus_requests(status: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    agent_user = aliased(User)
    query = (
        select(AgentBonusRequest, MerchantProfile, agent_user.username)
        .join(MerchantProfile, AgentBonusRequest.merchant_profile_id == MerchantProfile.id)
        .join(agent_user, AgentBonusRequest.agent_id == agent_user.id)
        .order_by(AgentBonusRequest.created_at.desc())
        .limit(200)
    )
    if status:
        try:
            query = query.where(AgentBonusRequest.status == AgentBonusStatus(status.upper()))
        except ValueError:
            raise HTTPException(status_code=400, detail="Unknown request status")

    rows = (await db.execute(query)).all()
    return [
        agent_svc.serialize_bonus_request(r, merchant=m, agent_name=agent_name, for_admin=True)
        for r, m, agent_name in rows
    ]


@router.post("/agent-bonus-requests/{request_id}/approve", dependencies=[Depends(require_admin)])
async def approve_agent_bonus_request(
    request_id: str,
    request: Request,
    req: Optional[BonusDecisionRequest] = None,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    """The only place a merchant's agent_bonus_pct is ever written."""
    row = (await db.execute(
        select(AgentBonusRequest, MerchantProfile)
        .join(MerchantProfile, AgentBonusRequest.merchant_profile_id == MerchantProfile.id)
        .where(AgentBonusRequest.id == request_id)
    )).first()
    if not row:
        raise HTTPException(status_code=404, detail="Request not found")
    bonus_request, merchant = row
    if bonus_request.status != AgentBonusStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"Already {bonus_request.status.value.lower()}")

    before = str(merchant.agent_bonus_pct or 0)
    merchant.agent_bonus_pct = bonus_request.requested_pct
    bonus_request.status = AgentBonusStatus.APPROVED
    bonus_request.decision_note = req.note if req else None
    bonus_request.reviewed_by_id = admin_user.id
    bonus_request.reviewed_at = datetime.now(timezone.utc)

    merchant_rate = Decimal(str(merchant.commission_rate_pct))
    resulting = max(Decimal("0"), merchant_rate - Decimal(str(bonus_request.requested_pct))).quantize(Decimal("0.01"))

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="APPROVE_AGENT_BONUS",
        before_state={"agent_bonus_pct": before},
        after_state={
            "request_id": bonus_request.id, "merchant_id": merchant.id,
            "business_name": merchant.business_name, "agent_user_id": bonus_request.agent_id,
            "agent_bonus_pct": str(bonus_request.requested_pct),
            "merchant_rate_pct": str(merchant_rate),
            "merchant_keeps_pct": str(resulting),
        },
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {
        "status": "success",
        "agent_bonus_pct": str(bonus_request.requested_pct),
        "merchant_keeps_pct": str(resulting),
        "zeroes_merchant": resulting <= 0,
    }


@router.post("/agent-bonus-requests/{request_id}/reject", dependencies=[Depends(require_admin)])
async def reject_agent_bonus_request(
    request_id: str,
    request: Request,
    req: Optional[BonusDecisionRequest] = None,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    bonus_request = (await db.execute(
        select(AgentBonusRequest).where(AgentBonusRequest.id == request_id)
    )).scalar_one_or_none()
    if not bonus_request:
        raise HTTPException(status_code=404, detail="Request not found")
    if bonus_request.status != AgentBonusStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"Already {bonus_request.status.value.lower()}")

    bonus_request.status = AgentBonusStatus.REJECTED
    bonus_request.decision_note = req.note if req else None
    bonus_request.reviewed_by_id = admin_user.id
    bonus_request.reviewed_at = datetime.now(timezone.utc)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="REJECT_AGENT_BONUS",
        after_state={"request_id": bonus_request.id, "requested_pct": str(bonus_request.requested_pct)},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success"}


class KycReverificationRequest(BaseModel):
    user_id: str
    reason: str = Field(..., min_length=3, max_length=500)


@router.post("/kyc/request-reverification", dependencies=[Depends(require_admin)])
async def request_kyc_reverification(
    req: KycReverificationRequest,
    request: Request,
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db)
):
    """Sends any user back through KYC.

    Deliberately reuses the rejection path rather than inventing a new state:
    the user already sees a "resubmit" screen for a rejected submission, and
    POST /kyc/submit already resets it to PENDING. Clearing is_kyc_verified is
    what gives this teeth - withdrawals check it, so the account cannot cash
    out until the documents are re-approved.
    """
    user = (await db.execute(select(User).where(User.id == req.user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    submission = (await db.execute(
        select(KYCSubmission).where(KYCSubmission.user_id == user.id)
    )).scalar_one_or_none()

    was_verified = bool(user.is_kyc_verified)
    user.is_kyc_verified = False
    if submission:
        submission.status = KYCStatus.REJECTED
        submission.rejection_reason = req.reason
        submission.reviewed_by_id = admin_user.id
        submission.reviewed_at = datetime.now(timezone.utc)

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="REQUEST_KYC_REVERIFICATION",
        before_state={"is_kyc_verified": was_verified},
        after_state={"user_id": user.id, "username": user.username, "reason": req.reason},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {
        "status": "success",
        "message": f"{user.username} must verify again before they can withdraw.",
        "had_submission": submission is not None,
    }


# --- Notification settings (Admin sees it, Super Admin changes it) ---

class SystemEmailRequest(BaseModel):
    system_notice_email: EmailStr


@router.get("/notification-settings", dependencies=[Depends(require_admin)])
async def get_notification_settings(db: AsyncSession = Depends(get_db)):
    from app.services.email_svc import EmailService

    # Enough to diagnose "nobody is getting emails" without shell access:
    # which host we are talking to, as whom, on which port, and - the part
    # that was invisible before - what the last failure actually said.
    missing = [
        name for name, value in (
            ("SMTP_HOST", settings.SMTP_HOST),
            ("SMTP_USERNAME", settings.SMTP_USERNAME),
            ("SMTP_PASSWORD", settings.SMTP_PASSWORD),
        ) if not value
    ]
    return {
        "system_notice_email": await notify_svc.get_system_email(db),
        "default": notify_svc.DEFAULT_SYSTEM_EMAIL,
        "sender": settings.SMTP_FROM_EMAIL,
        "sender_name": settings.SMTP_FROM_NAME,
        "smtp_configured": settings.smtp_configured,
        "smtp_host": settings.SMTP_HOST or None,
        "smtp_port": settings.SMTP_PORT,
        "smtp_username": settings.SMTP_USERNAME or None,
        "smtp_mode": "implicit TLS (SMTPS)" if settings.SMTP_PORT == 465 else ("STARTTLS" if settings.SMTP_USE_TLS else "plain"),
        "missing_settings": missing,
        "bcc_email": settings.NOTICE_BCC_EMAIL or None,
        "last_error": EmailService._last_error,
    }


class TestEmailRequest(BaseModel):
    to_email: EmailStr


@router.post("/notification-settings/test", dependencies=[Depends(require_admin)])
async def send_test_email(
    req: TestEmailRequest,
    db: AsyncSession = Depends(get_db),
):
    """Sends one real email and reports exactly what happened.

    Delivery problems were previously silent - a missing SMTP_HOST logged a
    warning inside the container and nothing else, so "emails aren't arriving"
    could not be told apart from "emails are arriving in spam". This answers
    that in one click.
    """
    from app.services.email_svc import EmailService

    if not settings.smtp_configured:
        missing = [n for n, v in (("SMTP_HOST", settings.SMTP_HOST), ("SMTP_USERNAME", settings.SMTP_USERNAME)) if not v]
        return {
            "sent": False,
            "reason": f"SMTP is not configured — {', '.join(missing)} is not set in the deployment environment.",
        }

    EmailService._last_error = None
    sent = await EmailService.send_notice(
        db, str(req.to_email),
        subject="Triptel email test",
        title="Email is working",
        intro="This is a test message sent from the admin console. If you are reading it, outgoing mail is configured correctly.",
        rows=[
            ("Sent to", str(req.to_email)),
            ("From", f"{settings.SMTP_FROM_NAME} <{settings.SMTP_FROM_EMAIL}>"),
            ("Server", f"{settings.SMTP_HOST}:{settings.SMTP_PORT}"),
            ("Blind copy", settings.NOTICE_BCC_EMAIL or "none"),
        ],
        footnote="Triggered by hand from the admin console.",
        # The admin is told the outcome right now; a silent re-send minutes
        # later would contradict the "failed" they were just shown.
        retry=False,
    )
    if sent:
        return {
            "sent": True,
            "reason": f"Sent to {req.to_email}"
                      + (f", blind-copied to {settings.NOTICE_BCC_EMAIL}" if settings.NOTICE_BCC_EMAIL else "")
                      + ". If it does not arrive within a minute or two, check the spam folder.",
        }
    return {"sent": False, "reason": EmailService._last_error or "The mail server rejected the message."}


@router.put("/notification-settings", dependencies=[Depends(require_super_admin)])
async def update_notification_settings(
    req: SystemEmailRequest,
    request: Request,
    admin_user: User = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db)
):
    """The mailbox every monetary notice is copied to."""
    try:
        change = await notify_svc.set_system_email(db, str(req.system_notice_email), admin_user.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    await AuditService.log_action(
        db, actor_id=admin_user.id, actor_role=admin_user.role.value,
        action="UPDATE_SYSTEM_NOTICE_EMAIL",
        before_state={"system_notice_email": change["before"]},
        after_state={"system_notice_email": change["after"]},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent")
    )
    await db.commit()
    return {"status": "success", "system_notice_email": change["after"]}


# --- FAQ articles (FR-C501) - plain staff-authored content the AI
# assistant's keyword lookup searches (kb_svc.find_faq). No audit log
# here unlike discount codes/system email above - this is editorial
# content, not a money- or security-sensitive setting. ---

def _serialize_faq(article: FaqArticle) -> dict:
    return {
        "id": article.id,
        "title": article.title,
        "body": article.body,
        "tags": article.tags or "",
        "is_active": article.is_active,
        "updated_at": article.updated_at,
    }


class FaqArticleRequest(BaseModel):
    title: str = Field(..., min_length=3, max_length=200)
    body: str = Field(..., min_length=1)
    tags: str = ""
    is_active: bool = True


@router.get("/faq", dependencies=[Depends(require_admin)])
async def list_faq_articles(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(FaqArticle).order_by(FaqArticle.updated_at.desc()))).scalars().all()
    return [_serialize_faq(a) for a in rows]


@router.post("/faq", dependencies=[Depends(require_admin)])
async def create_faq_article(req: FaqArticleRequest, db: AsyncSession = Depends(get_db)):
    article = FaqArticle(title=req.title.strip(), body=req.body.strip(), tags=req.tags.strip(), is_active=req.is_active)
    db.add(article)
    await db.commit()
    await db.refresh(article)
    return _serialize_faq(article)


@router.put("/faq/{article_id}", dependencies=[Depends(require_admin)])
async def update_faq_article(article_id: str, req: FaqArticleRequest, db: AsyncSession = Depends(get_db)):
    article = (await db.execute(select(FaqArticle).where(FaqArticle.id == article_id))).scalar_one_or_none()
    if not article:
        raise HTTPException(status_code=404, detail="FAQ article not found")
    article.title = req.title.strip()
    article.body = req.body.strip()
    article.tags = req.tags.strip()
    article.is_active = req.is_active
    await db.commit()
    await db.refresh(article)
    return _serialize_faq(article)


@router.delete("/faq/{article_id}", dependencies=[Depends(require_admin)])
async def delete_faq_article(article_id: str, db: AsyncSession = Depends(get_db)):
    article = (await db.execute(select(FaqArticle).where(FaqArticle.id == article_id))).scalar_one_or_none()
    if not article:
        raise HTTPException(status_code=404, detail="FAQ article not found")
    await db.delete(article)
    await db.commit()
    return {"status": "success"}
