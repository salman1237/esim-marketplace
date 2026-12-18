"""FR-A01: orders for the Triptel eSIM adapter.

POST /adapter-orders is public (the app's guest mode and the website's order
form both use it); a valid bearer token links the order to that account.
Staff list and update them under /admin/adapter-orders.

No price or payment here: see app/models/adapter_order.py.
"""
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime
from typing import Deque, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import require_admin
from app.core.security import decode_access_token
from app.models.adapter_order import ADAPTER_ORDER_STATUSES, AdapterOrder
from app.models.user import User, UserStatus
from app.services import notify_svc

router = APIRouter(tags=["Adapter orders"])

# A public form that sends email: a light per-client limit. In memory, which
# is right only because the backend runs as ONE container (docker-compose has
# no replicas, see CLAUDE.md) - with several instances each would count
# separately.
RATE_LIMIT = 5
RATE_WINDOW_SECONDS = 3600
_recent: Dict[str, Deque[float]] = defaultdict(deque)


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate(key: str) -> None:
    now = time.monotonic()
    hits = _recent[key]
    while hits and now - hits[0] > RATE_WINDOW_SECONDS:
        hits.popleft()
    if len(hits) >= RATE_LIMIT:
        raise HTTPException(
            status_code=429,
            detail="Too many adapter orders from this device. Please call or WhatsApp us instead.",
        )
    hits.append(now)


async def _optional_user(request: Request, db: AsyncSession) -> Optional[User]:
    """The signed-in customer, if a valid user token came with the request.
    A missing, bad or partner token just means a guest order - never a 401,
    since guests may order too."""
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    payload = decode_access_token(auth[7:].strip())
    if not payload or payload.get("role") == "PARTNER_API" or not payload.get("sub"):
        return None
    user = await db.get(User, payload["sub"])
    if not user or user.status == UserStatus.SUSPENDED:
        return None
    return user


class AdapterOrderCreate(BaseModel):
    full_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=6, max_length=40)
    email: Optional[EmailStr] = None
    address: str = Field(min_length=8, max_length=1000)
    quantity: int = Field(default=1, ge=1, le=10)
    note: Optional[str] = Field(default=None, max_length=1000)
    source: Literal["APP", "WEB"] = "WEB"

    @field_validator("full_name", "phone", "address", "note")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("phone")
    @classmethod
    def _phone_digits(cls, v: str) -> str:
        if sum(c.isdigit() for c in v) < 6:
            raise ValueError("Enter a phone number we can call.")
        return v


class AdapterOrderOut(BaseModel):
    id: str
    order_no: str
    full_name: str
    phone: str
    email: Optional[str]
    address: str
    quantity: int
    note: Optional[str]
    source: str
    status: str
    staff_note: Optional[str]
    user_id: Optional[str]
    created_at: datetime
    updated_at: Optional[datetime]

    model_config = {"from_attributes": True}


def _new_order_no() -> str:
    return f"ADP-{secrets.token_hex(3).upper()}"


@router.post("/adapter-orders", response_model=AdapterOrderOut, status_code=201)
async def create_adapter_order(
    req: AdapterOrderCreate, request: Request, db: AsyncSession = Depends(get_db),
):
    user = await _optional_user(request, db)
    _check_rate(f"user:{user.id}" if user else f"ip:{_client_key(request)}")

    email = str(req.email) if req.email else (user.email if user else None)
    for _ in range(5):
        order = AdapterOrder(
            order_no=_new_order_no(), user_id=user.id if user else None,
            full_name=req.full_name, phone=req.phone, email=email, address=req.address,
            quantity=req.quantity, note=req.note or None, source=req.source,
        )
        db.add(order)
        try:
            await db.commit()
            break
        except IntegrityError:  # an order_no collision: 16.7M values, rare
            await db.rollback()
    else:
        raise HTTPException(status_code=503, detail="Couldn't place the order. Please try again.")
    await db.refresh(order)

    notify_svc.adapter_ordered(
        order_no=order.order_no, full_name=order.full_name, phone=order.phone, email=order.email,
        address=order.address, quantity=order.quantity, note=order.note, source=order.source,
        customer_email=user.email if user else None,
    )
    return order


@router.get("/admin/adapter-orders", dependencies=[Depends(require_admin)])
async def list_adapter_orders(
    status: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    query = select(AdapterOrder).order_by(AdapterOrder.created_at.desc()).limit(500)
    if status:
        if status not in ADAPTER_ORDER_STATUSES:
            raise HTTPException(status_code=422, detail="Unknown status")
        query = query.where(AdapterOrder.status == status)
    orders = (await db.execute(query)).scalars().all()
    new_count = await db.scalar(select(func.count(AdapterOrder.id)).where(AdapterOrder.status == "NEW"))
    return {
        "orders": [AdapterOrderOut.model_validate(o).model_dump(mode="json") for o in orders],
        "new_count": new_count or 0,
        "statuses": list(ADAPTER_ORDER_STATUSES),
    }


class AdapterOrderUpdate(BaseModel):
    status: Optional[str] = None
    staff_note: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("status")
    @classmethod
    def _known(cls, v):
        if v is not None and v not in ADAPTER_ORDER_STATUSES:
            raise ValueError(f"status must be one of {', '.join(ADAPTER_ORDER_STATUSES)}")
        return v


@router.patch("/admin/adapter-orders/{order_id}", response_model=AdapterOrderOut,
              dependencies=[Depends(require_admin)])
async def update_adapter_order(order_id: str, req: AdapterOrderUpdate, db: AsyncSession = Depends(get_db)):
    order = await db.get(AdapterOrder, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Adapter order not found")
    if req.status is not None:
        order.status = req.status
    if req.staff_note is not None:
        order.staff_note = req.staff_note.strip() or None
    await db.commit()
    await db.refresh(order)
    return order
