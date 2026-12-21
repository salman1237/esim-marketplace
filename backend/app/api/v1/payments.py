import uuid
from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user, require_password_changed
from app.models.user import User
from app.models.wallet import Wallet, WalletType, LedgerRefType
from app.services import push_events
from app.services.supplier_settings_svc import get_enabled_suppliers, supplier_visible_filter
from typing import Optional

from app.models.catalog import Product
from app.services import currency_svc
from app.models.order import Order, OrderStatus, PaymentMethod
from app.schemas.order import OrderCreateRequest
from app.services.shurjopay_svc import ShurjoPayService
from app.services.currency_svc import CurrencyService
from app.services.ledger_svc import LedgerService
from app.services.topup_limits_svc import get_topup_limits
from app.services import day_pass_svc, discount_svc
from app.services.checkout_svc import resolve_beneficiary, RESELLER_ROLES
from app.services.order_fulfilment import start_fulfilment
from app.core.logging import get_logger
from app.services.email_svc import EmailService
from app.models.order import ESIMProfile, EsimTopupStatus
from app.schemas.esim_topup import TopupPurchaseRequest
from app.services import esim_topup_svc

logger = get_logger(__name__)

router = APIRouter(prefix="/payments", tags=["Payment Gateways"])


# Defaults live in topup_limits_svc; a Super Admin can change them from
# the admin console (needed to test the live gateway with a small amount).


def _checkout_url(pay_res) -> str | None:
    if not isinstance(pay_res, dict):
        return None
    return pay_res.get("checkout_url") or pay_res.get("checkoutUrl")


def _require_checkout_url(pay_res) -> None:
    """ShurjoPay answers HTTP 200 even when it refuses the payment - e.g.
    "Transaction amount 1.42 is less than the minimum required amount of
    10.00" for an amount under their 10 BDT floor - with the reason in
    sp_message. Passing that straight back means the customer sees why,
    instead of a blank "no checkout link" while the reason sits in the
    payment log."""
    if _checkout_url(pay_res):
        return
    message = pay_res.get("sp_message") or pay_res.get("message") if isinstance(pay_res, dict) else None
    raise HTTPException(status_code=400, detail=message or "The payment gateway did not return a checkout link. Please try again.")


@router.post("/shurjopay/topup")
async def topup_via_shurjopay(
    amount: Decimal,
    request: Request,
    currency: Optional[str] = None,
    current_user: User = Depends(require_password_changed),
    db: AsyncSession = Depends(get_db)
):
    """`amount` is in `currency` - the customer's own, defaulting to the base
    currency for older clients that only ever sent euros.

    Three currencies are in play and conflating them is the trap here: the
    customer types theirs, the wallet is held in EUR, and ShurjoPay always
    settles in BDT.
    """
    entered = (currency or settings.BASE_CURRENCY).strip().upper()
    if not currency_svc.is_supported(entered):
        raise HTTPException(status_code=400, detail=f"{entered} isn't a currency we hold a rate for")

    if amount <= 0:
        raise HTTPException(status_code=400, detail="Enter an amount greater than zero")

    # Limits are configured in the base currency, so the check happens there.
    if entered == settings.BASE_CURRENCY:
        amount_base = amount
    else:
        rate = await CurrencyService.get_effective_rate(db, entered)
        amount_base = (amount / rate).quantize(Decimal("0.0001"))

    min_topup, max_topup = await get_topup_limits(db)
    if amount_base < min_topup or amount_base > max_topup:
        raise HTTPException(
            status_code=400,
            detail=f"Amount must be between {min_topup} and {max_topup} {settings.BASE_CURRENCY}",
        )

    # A customer who typed taka is charged exactly the taka they typed:
    # round-tripping it through EUR would bill them a slightly different
    # number than the one on screen.
    if entered == "BDT":
        amount_bdt = amount.quantize(Decimal("0.0001"))
    else:
        amount_bdt = await CurrencyService.convert(db, amount_base, "BDT")

    order_id = f"TOPUP-{current_user.id}-{uuid.uuid4().hex[:10]}"

    pay_res = await ShurjoPayService.initiate_payment(
        db, order_id=order_id,
        amount_bdt=amount_bdt,
        customer_name=current_user.full_name or current_user.username,
        customer_email=current_user.email,
        customer_phone=current_user.phone or "01700000000",
        client_ip=request.client.host if request.client else "127.0.0.1"
    )
    await db.commit()
    _require_checkout_url(pay_res)
    return pay_res


@router.post("/shurjopay/order-initiate")
async def initiate_order_via_shurjopay(
    req: OrderCreateRequest,
    request: Request,
    current_user: User = Depends(require_password_changed),
    db: AsyncSession = Depends(get_db)
):
    """Pays for a specific eSIM directly via ShurjoPay instead of wallet
    balance - orders.py's /orders/checkout only accepts WALLET and points
    here for anything else. The order is created PENDING now and only
    actually provisioned when the gateway callback confirms payment (see
    shurjopay_callback below) - unlike the wallet path, there's no way to
    charge synchronously here, the customer has to complete checkout on
    ShurjoPay's own page first.
    """
    if req.is_buy_for_user and current_user.role not in RESELLER_ROLES:
        raise HTTPException(status_code=403, detail="Only merchants, admins, and super admins can buy for another user")

    enabled_suppliers = await get_enabled_suppliers(db)
    p_res = await db.execute(
        select(Product).where(
            Product.id == req.product_id, Product.is_active == True,
            supplier_visible_filter(Product.supplier_reference, enabled_suppliers),
        )
    )
    product = p_res.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found or inactive")

    try:
        beneficiary_id, new_account = await resolve_beneficiary(
            db, current_user, req.is_buy_for_user, req.auto_create_user,
            req.beneficiary_username, req.beneficiary_email, req.beneficiary_phone
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    # FR-M02: same server-side Day Pass pricing as the wallet path.
    try:
        list_price, cost_amount, day_pass = await day_pass_svc.checkout_terms(db, product, req.days)
    except day_pass_svc.DayPassError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        discount_code, discount_amount = await discount_svc.resolve_for_checkout(
            db, req.discount_code, current_user, product, list_price
        )
    except discount_svc.DiscountError as e:
        raise HTTPException(status_code=400, detail=str(e))
    total_cost = list_price - discount_amount

    order_no = f"ORD-{uuid.uuid4().hex[:6].upper()}"
    order = Order(
        order_no=order_no,
        buyer_id=current_user.id,
        beneficiary_id=beneficiary_id,
        product_id=product.id,
        total_amount=total_cost,
        cost_amount=cost_amount,
        currency=product.currency,
        payment_method=PaymentMethod.SHURJOPAY,
        status=OrderStatus.PENDING,
        is_reseller_order=req.is_buy_for_user
    )
    day_pass_svc.apply_to_order(order, day_pass)
    db.add(order)
    await db.flush()

    if discount_code:
        await discount_svc.apply_to_order(db, order, discount_code, current_user.id, discount_amount)

    # The gateway is asked for the discounted amount, so the customer pays
    # what the checkout page showed them.
    amount_bdt = await CurrencyService.convert(db, total_cost, "BDT")
    # "ORDERPAY-" prefix distinguishes this from a wallet TOPUP- callback;
    # the order id itself (a UUID, so already globally unique) is the
    # entire remainder - no need for the extra random suffix TOPUP uses.
    # The "-M-" marker is how the callback later tells a mobile-initiated
    # order apart from a web one - see shurjopay_callback and
    # _complete_gateway_order below. ".startswith('ORDERPAY-')" still
    # matches both forms, so is_order_payment detection is unaffected.
    sp_reference = f"ORDERPAY-M-{order.id}" if req.mobile else f"ORDERPAY-{order.id}"

    try:
        pay_res = await ShurjoPayService.initiate_payment(
            db, order_id=sp_reference,
            amount_bdt=amount_bdt,
            customer_name=current_user.full_name or current_user.username,
            customer_email=current_user.email,
            customer_phone=current_user.phone or "01700000000",
            client_ip=request.client.host if request.client else "127.0.0.1"
        )
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=502, detail=f"Could not start ShurjoPay checkout: {e}")

    if not _checkout_url(pay_res):
        # Don't leave behind a PENDING order that can never be paid.
        await db.rollback()
        _require_checkout_url(pay_res)

    await db.commit()

    # Sent here rather than from the payment callback because the plaintext
    # password only exists in this request - the database has nothing but
    # its hash, so a credential not emailed now is lost for good. The
    # account is real from this point whether or not the card payment
    # completes, and the mail says it was opened for them.
    if new_account:
        try:
            await EmailService.send_account_created(
                db, new_account["email"],
                username=new_account["username"],
                password=new_account["password"],
                password_is_phone=new_account["password_is_phone"],
                created_by=current_user.full_name or current_user.username,
                for_order=order.order_no,
            )
        except Exception as e:
            logger.warning("beneficiary_account_email_failed", order_id=order.id, error=str(e))

    return {**pay_res, "order_id": order.id, "order_no": order.order_no}


@router.post("/shurjopay/esim-topup-initiate")
async def initiate_esim_topup_via_shurjopay(
    esim_id: str,
    req: TopupPurchaseRequest,
    request: Request,
    current_user: User = Depends(require_password_changed),
    db: AsyncSession = Depends(get_db),
):
    """Pays for an eSIM data top-up via ShurjoPay instead of wallet balance
    - mirrors initiate_order_via_shurjopay above: the EsimTopup row is
    created PENDING now and the supplier is only ever called once the
    gateway callback confirms payment (see complete_gateway_topup in
    esim_topup_svc.py), never here."""
    profile = (await db.execute(select(ESIMProfile).where(ESIMProfile.id == esim_id))).scalar_one_or_none()
    order_for_product = (
        await db.execute(select(Order).where(Order.id == profile.order_id))
    ).scalar_one_or_none() if profile else None
    # Same ownership rule as GET /esims/{id}/status (esims.py's _load) -
    # beneficiary or buyer, and the same 404 (not 403) for anyone else so
    # an eSIM id can't be probed for existence.
    allowed = profile and order_for_product and current_user.id in (profile.beneficiary_id, order_for_product.buyer_id)
    if not allowed:
        raise HTTPException(status_code=404, detail="eSIM not found")

    product = (
        await db.execute(select(Product).where(Product.id == order_for_product.product_id))
    ).scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="eSIM not found")

    try:
        topup = await esim_topup_svc.create_pending_gateway_topup(db, profile, product, req.package_code, current_user.id)
    except esim_topup_svc.TopupNotAvailable as e:
        raise HTTPException(status_code=400, detail=str(e))

    amount_bdt = await CurrencyService.convert(db, Decimal(str(topup.retail_price)), "BDT")
    sp_reference = f"ESIMTOPUP-{topup.id}"

    try:
        pay_res = await ShurjoPayService.initiate_payment(
            db, order_id=sp_reference,
            amount_bdt=amount_bdt,
            customer_name=current_user.full_name or current_user.username,
            customer_email=current_user.email,
            customer_phone=current_user.phone or "01700000000",
            client_ip=request.client.host if request.client else "127.0.0.1"
        )
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=502, detail=f"Could not start ShurjoPay checkout: {e}")

    if not _checkout_url(pay_res):
        await db.rollback()
        _require_checkout_url(pay_res)

    await db.commit()
    return {**pay_res, "topup_id": topup.id}


@router.get("/shurjopay/callback")
async def shurjopay_callback(
    order_id: str = Query(...),
    db: AsyncSession = Depends(get_db)
):
    """`order_id` here is ShurjoPay's own sp_order_id (e.g. "sp6a99c..."),
    not the "TOPUP-{user_id}-..." reference we sent them — confirmed by
    actually completing a sandbox payment end-to-end: their return_url
    redirect comes back as "?order_id=<their sp_order_id>", and that's the
    only identifier a real callback ever gives us. Our own reference is
    recovered from the verification response's customer_order_id field,
    which ShurjoPay echoes back for us.

    Also: GET /api/verification always returns a JSON array ([{...}]), not
    a bare object — confirmed the same way. Both of these were previously
    unhandled and would have made every real top-up fail (order-not-found
    from ShurjoPay, or an AttributeError from treating the list as a dict).
    """
    def _fail(reason: str, redirect_path: str = "/wallet", query_key: str = "topup", mobile: bool = False) -> RedirectResponse:
        # query_key stays "topup" by default — the wallet page only reads
        # ?topup=..., not ?payment=...; the ORDERPAY branch below passes
        # query_key="payment" explicitly for its own /my-esims redirect.
        # mobile=True (only ever passed once customer_order_id has been
        # parsed and starts with "ORDERPAY-M-") sends the app's custom
        # scheme instead of the web frontend - redirect_path is a web path
        # and has no meaning there.
        if mobile:
            return RedirectResponse(f"{settings.MOBILE_APP_RETURN_SCHEME}?{query_key}=failed&reason={reason}", status_code=302)
        sep = "&" if "?" in redirect_path else "?"
        return RedirectResponse(f"{settings.FRONTEND_BASE_URL}{redirect_path}{sep}{query_key}=failed&reason={reason}", status_code=302)

    verification = await ShurjoPayService.verify_payment(db, order_id)
    record = verification[0] if isinstance(verification, list) and verification else verification
    if not isinstance(record, dict):
        await db.commit()
        return _fail("unexpected_response")

    # Checked before sp_code so an unpaid/failed ORDERPAY order redirects
    # back to /my-esims (where the purchase happened) instead of /wallet —
    # sp_code alone can't tell these two payment kinds apart, only
    # customer_order_id's prefix can.
    customer_order_id = record.get("customer_order_id") or ""
    is_order_payment = customer_order_id.startswith("ORDERPAY-")
    is_mobile_order = customer_order_id.startswith("ORDERPAY-M-")
    is_esim_topup_payment = customer_order_id.startswith("ESIMTOPUP-")

    sp_code = record.get("sp_code")
    if str(sp_code) != "1000":
        await db.commit()
        if is_order_payment:
            return _fail("not_paid", "/my-esims", "payment", mobile=is_mobile_order)
        if is_esim_topup_payment:
            return _fail("not_paid", "/my-esims", "topup")
        return _fail("not_paid")

    if is_order_payment:
        return await _complete_gateway_order(db, customer_order_id, _fail, is_mobile_order)

    if is_esim_topup_payment:
        return await _complete_gateway_esim_topup(db, customer_order_id, _fail)

    if not customer_order_id.startswith("TOPUP-"):
        await db.commit()
        return _fail("unknown_order")

    # Format is "TOPUP-{user_id}-{random_suffix}"; user_id (a UUID) itself
    # contains hyphens, so strip the known prefix/suffix rather than splitting.
    remainder = customer_order_id[len("TOPUP-"):]
    user_id, _, suffix = remainder.rpartition("-")
    if not user_id or not suffix:
        await db.commit()
        return _fail("malformed_order")

    amount_paid_bdt = Decimal(str(record.get("amount", "0")))

    res = await db.execute(select(User).where(User.id == user_id))
    user = res.scalar_one_or_none()
    if not user:
        await db.commit()
        return _fail("unknown_user")

    w_res = await db.execute(
        select(Wallet).where(Wallet.user_id == user.id, Wallet.wallet_type == WalletType.DEFAULT)
    )
    wallet = w_res.scalar_one_or_none()
    if not wallet:
        await db.commit()
        return _fail("no_wallet")

    # Convert the BDT actually paid back into the base currency
    rate = await CurrencyService.get_effective_rate(db, "BDT")
    amount_base = (amount_paid_bdt / rate).quantize(Decimal("0.0001"))

    # idempotency_key keyed on ShurjoPay's own order_id (globally unique)
    # means a replayed/duplicate callback for the same order can never
    # credit the wallet twice.
    await LedgerService.credit(
        db, wallet.id, amount_base,
        LedgerRefType.DEPOSIT_GATEWAY,
        ref_id=order_id,
        description=f"ShurjoPay Deposit: {amount_paid_bdt} BDT",
        idempotency_key=f"shurjopay-{order_id}"
    )
    push_events.wallet_credited(db, user_id=user.id, ref=f"shurjopay-{order_id}", manual=False)
    await db.commit()
    return RedirectResponse(f"{settings.FRONTEND_BASE_URL}/wallet?topup=success", status_code=302)


@router.api_route("/shurjopay/ipn", methods=["GET", "POST"])
async def shurjopay_ipn(request: Request, db: AsyncSession = Depends(get_db)):
    """ShurjoPay's server-to-server payment notification (IPN). Covers the
    customer who pays and then closes the tab before the browser return
    reaches /callback - without it that payment would never be credited.

    The notification body is never trusted: only the sp order_id is read
    from it, and the payment is re-verified with ShurjoPay's API through
    exactly the same path as the browser return. That path is idempotent
    (ledger idempotency key for top-ups, PENDING check under a row lock for
    eSIM orders), so whichever of the two arrives first does the work and
    the other is a no-op."""
    order_id = request.query_params.get("order_id")
    if not order_id:
        try:
            if "json" in request.headers.get("content-type", ""):
                body = await request.json()
                order_id = body.get("order_id") if isinstance(body, dict) else None
            else:
                order_id = (await request.form()).get("order_id")
        except Exception:
            order_id = None
    if not order_id or not isinstance(order_id, str):
        return JSONResponse({"status": "error", "detail": "order_id is required"}, status_code=400)

    result = await shurjopay_callback(order_id=order_id.strip(), db=db)
    location = result.headers.get("location", "")
    confirmed = "=failed" not in location
    logger.info("shurjopay_ipn_processed", sp_order_id=order_id, confirmed=confirmed)
    return {"status": "received", "order_id": order_id, "payment": "confirmed" if confirmed else "not_confirmed"}


async def _complete_gateway_esim_topup(db: AsyncSession, customer_order_id: str, _fail) -> RedirectResponse:
    """Completes a ShurjoPay-paid eSIM data top-up - hands off to
    esim_topup_svc.complete_gateway_topup, which is where the actual
    esim/topup supplier call happens (never here, and never at initiate
    time - see create_pending_gateway_topup's own docstring)."""
    topup_id = customer_order_id[len("ESIMTOPUP-"):]
    topup = await esim_topup_svc.complete_gateway_topup(db, topup_id)
    if not topup:
        return _fail("unknown_topup", "/my-esims", "topup")

    redirect_path = f"/my-esims/{topup.esim_profile_id}"
    if topup.status == EsimTopupStatus.COMPLETED:
        return RedirectResponse(f"{settings.FRONTEND_BASE_URL}{redirect_path}?topup=success", status_code=302)
    return RedirectResponse(f"{settings.FRONTEND_BASE_URL}{redirect_path}?topup=failed", status_code=302)


def _gateway_order_success_redirect(order_id: str, mobile: bool) -> RedirectResponse:
    if mobile:
        return RedirectResponse(f"{settings.MOBILE_APP_RETURN_SCHEME}?order={order_id}", status_code=302)
    return RedirectResponse(f"{settings.FRONTEND_BASE_URL}/my-esims?order={order_id}", status_code=302)


async def _complete_gateway_order(db: AsyncSession, customer_order_id: str, _fail, is_mobile: bool = False) -> RedirectResponse:
    """Completes a direct-gateway eSIM purchase (POST
    /payments/shurjopay/order-initiate) once ShurjoPay confirms payment.
    Hands off to the same background fulfil_order() the wallet checkout
    uses, so provisioning, refunds and the delivery email can't drift
    between the two payment methods."""
    prefix = "ORDERPAY-M-" if is_mobile else "ORDERPAY-"
    db_order_id = customer_order_id[len(prefix):]

    # Row lock: the browser return and the IPN can arrive together for the
    # same payment. Without it both could read PENDING and start fulfilment
    # twice - two VivaPe purchases for one payment.
    res = await db.execute(select(Order).where(Order.id == db_order_id).with_for_update())
    order = res.scalar_one_or_none()
    if not order:
        await db.commit()
        return _fail("unknown_order", "/my-esims", "payment", mobile=is_mobile)

    if order.status != OrderStatus.PENDING:
        # Already handed off (a replayed callback) or otherwise not awaiting
        # payment - starting fulfilment again would duplicate the eSIM.
        # Redirect to the same polling view so a replay still shows status.
        await db.commit()
        return _gateway_order_success_redirect(order.id, is_mobile)

    p_res = await db.execute(select(Product).where(Product.id == order.product_id))
    product = p_res.scalar_one_or_none()
    if not product:
        await db.commit()
        return _fail("product_no_longer_available", "/my-esims", "payment", mobile=is_mobile)

    # Payment is confirmed: hand off to background fulfilment and redirect
    # at once, rather than holding the customer's browser on a blank
    # redirect for the ~10-30s supplier call. The My eSIMs page polls this
    # order and shows the outcome. If provisioning fails, fulfil_order
    # refunds the full amount to the wallet (no gateway refund API is wired
    # up, so wallet credit is the compensation). Moving off PENDING is also
    # what makes a replayed callback a no-op.
    order.status = OrderStatus.PROCESSING
    await db.commit()
    start_fulfilment(order.id)
    return _gateway_order_success_redirect(order.id, is_mobile)
