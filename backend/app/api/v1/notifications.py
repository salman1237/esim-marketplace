"""FR-N01/N02: push notifications.

Customer app (bearer token):
  POST   /notifications/devices          register this install's FCM token
  DELETE /notifications/devices/{token}  forget it (sign-out)
  GET    /notifications                  the in-app inbox

Admin panel:
  GET    /admin/push-notifications          history + whether Firebase is configured
  POST   /admin/push-notifications          send to everyone, or one customer by email
"""
from datetime import datetime, timezone
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user, require_admin
from app.models.push import PUSH_PLATFORMS, PushDevice, PushNotification
from app.models.user import User
from app.services import push_svc

router = APIRouter(tags=["Notifications"])


class DeviceIn(BaseModel):
    token: str = Field(min_length=20, max_length=512)
    platform: Literal["android", "ios"] = "android"
    app_version: Optional[str] = Field(default=None, max_length=40)

    @field_validator("token")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v or any(c.isspace() for c in v):
            raise ValueError("Invalid token")
        return v


class NotificationOut(BaseModel):
    id: str
    kind: str
    title: str
    body: str
    data: dict
    created_at: Optional[datetime]


def _out(n: PushNotification) -> dict:
    return {
        "id": n.id, "kind": n.kind, "title": n.title, "body": n.body,
        "data": n.data or {}, "created_at": n.created_at,
    }


@router.post("/notifications/devices", status_code=204)
async def register_device(
    body: DeviceIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upsert by token: a token belongs to whoever registered it last, so a
    phone that signs out and in as someone else stops getting the first
    account's alerts."""
    assert body.platform in PUSH_PLATFORMS
    now = datetime.now(timezone.utc)
    device = (await db.execute(select(PushDevice).where(PushDevice.token == body.token))).scalar_one_or_none()
    if device is None:
        db.add(PushDevice(user_id=current_user.id, token=body.token, platform=body.platform,
                          app_version=body.app_version, last_seen_at=now))
    else:
        device.user_id = current_user.id
        device.platform = body.platform
        device.app_version = body.app_version
        device.last_seen_at = now
    await db.commit()


@router.delete("/notifications/devices/{token}", status_code=204)
async def unregister_device(
    token: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await db.execute(delete(PushDevice).where(PushDevice.token == token, PushDevice.user_id == current_user.id))
    await db.commit()


@router.get("/notifications", response_model=List[NotificationOut])
async def my_notifications(
    limit: int = Query(50, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    q = push_svc.inbox_query(current_user.id, current_user.created_at)
    rows = (await db.execute(q.order_by(PushNotification.created_at.desc()).limit(limit))).scalars().all()
    return [_out(n) for n in rows]


# --- admin -----------------------------------------------------------------

class AdminSendIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=1000)
    target: Literal["ALL", "USER"] = "ALL"
    user_email: Optional[EmailStr] = None


@router.get("/admin/push-notifications")
async def admin_list(
    limit: int = Query(50, ge=1, le=200),
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.execute(
        select(PushNotification, User.email)
        .outerjoin(User, PushNotification.user_id == User.id)
        .order_by(PushNotification.created_at.desc())
        .limit(limit)
    )).all()
    devices = (await db.execute(select(func.count(PushDevice.id)))).scalar_one()
    return {
        "configured": push_svc.is_configured(),
        "devices": devices,
        "items": [
            {**_out(n), "user_email": email, "sent_count": n.sent_count, "failed_count": n.failed_count}
            for n, email in rows
        ],
    }


@router.post("/admin/push-notifications", status_code=201)
async def admin_send(
    body: AdminSendIn,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    user_id = None
    if body.target == "USER":
        if not body.user_email:
            raise HTTPException(status_code=422, detail="Enter the customer's email.")
        user = (await db.execute(
            select(User).where(func.lower(User.email) == body.user_email.lower())
        )).scalar_one_or_none()
        if user is None:
            raise HTTPException(status_code=404, detail="No customer with that email.")
        user_id = user.id
    n = await push_svc.create_and_send(
        db, title=body.title.strip(), body=body.body.strip(), user_id=user_id,
        kind="ADMIN", created_by=admin.id,
    )
    return {**_out(n), "sent_count": n.sent_count, "failed_count": n.failed_count,
            "configured": push_svc.is_configured()}
