"""FR-N01..N03: push notifications to the customer app via Firebase Cloud
Messaging HTTP v1, plus the automatic package alerts.

No Firebase SDK: an OAuth2 access token is minted from the service account
(RS256 JWT via python-jose, exchanged at Google's token endpoint with httpx -
both already dependencies) and each token gets one POST. HTTP v1 has no
multicast, so sends run concurrently under a small semaphore.

Every notification is stored first (it's the customer's in-app inbox entry),
then delivered. Unconfigured Firebase (no service account) still stores it:
the inbox works, phones just don't buzz.

The in-memory access-token cache is per process, which is fine with the one
backend container (CLAUDE.md); several containers would each mint their own
token, which is also fine (Google allows many concurrent tokens).
"""
import asyncio
import base64
import json
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Iterable, Optional

import httpx
from jose import jwt
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.models.catalog import Product
from app.models.esim_telemetry import ESIMTelemetry
from app.models.order import ESIMProfile, ESIMStatus, Order
from app.models.push import PushDevice, PushNotification

logger = get_logger(__name__)

TOKEN_URL = "https://oauth2.googleapis.com/token"
FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_SEND_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
# The app creates this Android channel (FR-G18); FCM falls back to a
# default channel if the app is older than that.
ANDROID_CHANNEL_ID = "triptel_alerts"
SEND_CONCURRENCY = 10

# Package alerts (FR-N03): when to warn, and the once-only key per eSIM.
EXPIRY_WARNINGS = (
    # (key, warn when this much validity or less is left)
    ("expiry3d", timedelta(days=3)),
    ("expiry1d", timedelta(days=1)),
)
LOW_DATA_PCT_LEFT = Decimal("20")
ALERT_PAGE_SIZE = 200
# No plan sold here runs longer than a year: older orders are never candidates.
CANDIDATE_MAX_AGE = timedelta(days=400)
# The job runs hourly; a snapshot younger than this isn't re-fetched.
SNAPSHOT_MAX_AGE = timedelta(minutes=55)

_token_cache: dict = {"token": None, "expires_at": 0.0}


class PushNotConfigured(Exception):
    pass


def service_account() -> Optional[dict]:
    raw = (settings.FIREBASE_SERVICE_ACCOUNT_JSON or "").strip()
    if not raw:
        return None
    try:
        if not raw.startswith("{"):
            raw = base64.b64decode(raw).decode("utf-8")
        info = json.loads(raw)
    except Exception:
        logger.warning("firebase_service_account_unreadable")
        return None
    if not all(info.get(k) for k in ("client_email", "private_key", "project_id")):
        logger.warning("firebase_service_account_incomplete")
        return None
    return info


def is_configured() -> bool:
    return service_account() is not None


async def _access_token(client: httpx.AsyncClient, sa: dict) -> str:
    now = time.time()
    if _token_cache["token"] and _token_cache["expires_at"] - 60 > now:
        return _token_cache["token"]
    issued = int(now)
    assertion = jwt.encode(
        {"iss": sa["client_email"], "scope": FCM_SCOPE, "aud": TOKEN_URL, "iat": issued, "exp": issued + 3600},
        sa["private_key"],
        algorithm="RS256",
    )
    res = await client.post(
        TOKEN_URL,
        data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
        timeout=15,
    )
    res.raise_for_status()
    body = res.json()
    _token_cache["token"] = body["access_token"]
    _token_cache["expires_at"] = now + int(body.get("expires_in", 3600))
    return _token_cache["token"]


def _message(token: str, title: str, body: str, data: Optional[dict]) -> dict:
    return {
        "message": {
            "token": token,
            "notification": {"title": title, "body": body},
            "data": {str(k): str(v) for k, v in (data or {}).items()},
            "android": {"priority": "high", "notification": {"channel_id": ANDROID_CHANNEL_ID}},
        }
    }


async def _post_message(client: httpx.AsyncClient, url: str, access_token: str, payload: dict) -> str:
    """'ok', 'invalid' (token is dead: delete it) or 'error' (try again later)."""
    try:
        res = await client.post(url, json=payload, headers={"Authorization": f"Bearer {access_token}"}, timeout=15)
    except httpx.HTTPError as e:
        logger.warning("fcm_send_network_error", error=str(e))
        return "error"
    if res.status_code == 200:
        return "ok"
    text = res.text
    # UNREGISTERED (404) = app uninstalled / token rotated; a 400 naming the
    # token = it was never valid. Either way it will never work again.
    if res.status_code == 404 or (res.status_code == 400 and "registration token" in text.lower()):
        return "invalid"
    # UNREGISTERED anywhere, or SENDER_ID_MISMATCH (403: a token from another
    # Firebase project) - neither will ever work.
    if "UNREGISTERED" in text or "SENDER_ID_MISMATCH" in text:
        return "invalid"
    logger.warning("fcm_send_failed", status=res.status_code, body=text[:300])
    return "error"


async def send_to_tokens(
    db: AsyncSession, tokens: Iterable[str], title: str, body: str, data: Optional[dict] = None
) -> tuple[int, int]:
    """(sent, failed). Dead tokens are deleted. Raises PushNotConfigured."""
    sa = service_account()
    if sa is None:
        raise PushNotConfigured()
    tokens = list(dict.fromkeys(tokens))
    if not tokens:
        return 0, 0
    url = FCM_SEND_URL.format(project=sa["project_id"])
    sem = asyncio.Semaphore(SEND_CONCURRENCY)
    async with httpx.AsyncClient() as client:
        access = await _access_token(client, sa)

        async def one(t: str) -> str:
            async with sem:
                return await _post_message(client, url, access, _message(t, title, body, data))

        results = await asyncio.gather(*(one(t) for t in tokens))
    dead = [t for t, r in zip(tokens, results) if r == "invalid"]
    if dead:
        await db.execute(delete(PushDevice).where(PushDevice.token.in_(dead)))
        await db.commit()
    sent = sum(1 for r in results if r == "ok")
    return sent, len(tokens) - sent


async def deliver(db: AsyncSession, notification: PushNotification) -> PushNotification:
    """Push a stored notification to its user's devices (or every device for
    a broadcast) and record the counts. Never raises for a delivery problem."""
    q = select(PushDevice.token)
    if notification.user_id is not None:
        q = q.where(PushDevice.user_id == notification.user_id)
    tokens = (await db.execute(q)).scalars().all()
    try:
        sent, failed = await send_to_tokens(db, tokens, notification.title, notification.body, notification.data)
    except PushNotConfigured:
        logger.info("push_not_configured_inbox_only", notification_id=notification.id)
        sent, failed = 0, 0
    except Exception as e:
        logger.warning("push_delivery_failed", notification_id=notification.id, error=str(e))
        sent, failed = 0, len(tokens)
    notification.sent_count = sent
    notification.failed_count = failed
    await db.commit()
    return notification


async def create_and_send(
    db: AsyncSession,
    *,
    title: str,
    body: str,
    user_id: Optional[str] = None,
    kind: str = "ADMIN",
    data: Optional[dict] = None,
    esim_profile_id: Optional[str] = None,
    dedupe_key: Optional[str] = None,
    created_by: Optional[str] = None,
) -> Optional[PushNotification]:
    """Store then deliver. Returns None if `dedupe_key` was already used (the
    alert went out before) - decided by the unique index, not a pre-check."""
    n = PushNotification(
        title=title, body=body, user_id=user_id, kind=kind, data=data or {},
        esim_profile_id=esim_profile_id, dedupe_key=dedupe_key, created_by=created_by,
    )
    # A SAVEPOINT, so a duplicate only undoes this insert: a full rollback
    # would expire every object the caller holds (the alert job's eSIM rows).
    try:
        async with db.begin_nested():
            db.add(n)
    except IntegrityError:
        return None
    await db.commit()
    return await deliver(db, n)


def inbox_query(user_id: str, user_created_at: Optional[datetime]):
    """A customer's notifications: their own, plus broadcasts sent since they
    signed up (an old announcement isn't news to a brand-new account)."""
    broadcast = PushNotification.user_id.is_(None)
    if user_created_at is not None:
        broadcast = broadcast & (PushNotification.created_at >= user_created_at)
    return select(PushNotification).where(or_(PushNotification.user_id == user_id, broadcast))


# --- FR-N03 package alerts ---------------------------------------------------

def _fmt_mb(mb: Decimal) -> str:
    if mb >= 1024:
        return f"{(mb / Decimal(1024)).quantize(Decimal('0.1'))} GB"
    return f"{mb.quantize(Decimal('1'))} MB"


def _as_dt(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def alerts_for(snapshot: dict, now: datetime) -> list[tuple[str, str, str, str]]:
    """The alerts an eSIM is due, from esim_telemetry_svc.serialize()'s shape:
    [(dedupe_suffix, kind, title, body)]. Pure, so the thresholds are tested
    without a scheduler.

    - Only an activated plan can expire or run low: an uninstalled eSIM's
      dates describe its install window, not the plan.
    - A plan that has already ended gets nothing (VivaPe eSIMs stay ACTIVE
      after their plan ends, so the job does see them).
    - The suffix carries the plan's cycle (expiry date / data allowance), so
      after a top-up extends the plan the customer can be warned again.
    """
    out: list[tuple[str, str, str, str]] = []
    if not snapshot.get("status", {}).get("is_activated"):
        return out
    title = snapshot.get("product", {}).get("title") or "Your eSIM"
    validity = snapshot.get("validity") or {}
    days = validity.get("days")
    expires_at = _as_dt(validity.get("expires_at"))
    activated_at = _as_dt(validity.get("activated_at"))
    if expires_at is None and activated_at is not None and days:
        expires_at = activated_at + timedelta(days=int(days))
    if expires_at is not None and expires_at <= now:
        return out

    if expires_at is not None:
        left = expires_at - now
        # A plan this short is "about to expire" from the moment it starts:
        # warn only for thresholds shorter than the plan itself.
        due = [(k, w) for k, w in EXPIRY_WARNINGS
               if left <= w and not (days and timedelta(days=int(days)) <= w)]
        if due:
            # Only the tightest threshold that applies: a plan bought with
            # 20 hours left shouldn't get "3 days left" and "1 day left".
            key, _w = min(due, key=lambda kw: kw[1])
            hours = int(left.total_seconds() // 3600)
            when = ("less than an hour" if hours < 1 else f"about {hours} hours" if hours < 48
                    else f"about {left.days} days")
            out.append((f"{key}:{expires_at.date().isoformat()}", "EXPIRY", f"{title} expires soon",
                        f"Your plan ends in {when}. Top up or get a new plan to stay connected."))

    usage = snapshot.get("usage", {}) or {}
    allowance = usage.get("allowance_mb")
    remaining = usage.get("remaining_mb")
    if allowance and remaining is not None:
        allowance_d, remaining_d = Decimal(str(allowance)), Decimal(str(remaining))
        if allowance_d > 0 and remaining_d > 0 and remaining_d / allowance_d * 100 <= LOW_DATA_PCT_LEFT:
            out.append((f"lowdata20:{int(allowance_d)}", "LOW_DATA", f"{title}: data running low",
                        f"Only {_fmt_mb(remaining_d)} left. Top up now so you don't lose connection."))
    return out


async def send_package_alerts(db: AsyncSession, *, now: Optional[datetime] = None) -> dict:
    """Hourly job: warn customers whose plan is about to expire or run out of
    data, once per eSIM per threshold per plan cycle.

    Candidates are filtered in SQL to plans that can still be running (no
    known end, or an end in the future), so finished eSIMs never crowd out
    live ones. A snapshot fresher than SNAPSHOT_MAX_AGE is used as is; only
    older ones are refreshed from the supplier."""
    from app.services import esim_telemetry_svc  # local: avoids an import cycle at startup

    now = now or datetime.now(timezone.utc)
    known_end = func.coalesce(ESIMProfile.expires_at, ESIMTelemetry.expires_at)
    query = (
        select(ESIMProfile, Order, Product, ESIMTelemetry)
        .join(Order, ESIMProfile.order_id == Order.id)
        .join(Product, Order.product_id == Product.id)
        .outerjoin(ESIMTelemetry, ESIMTelemetry.esim_profile_id == ESIMProfile.id)
        .where(ESIMProfile.status.in_([ESIMStatus.INSTALLED, ESIMStatus.ACTIVE, ESIMStatus.RELEASED]))
        .where(or_(known_end.is_(None), known_end > now))
        .where(Order.created_at >= now - CANDIDATE_MAX_AGE)
        .order_by(ESIMProfile.id)
    )
    checked = sent = 0
    offset = 0
    while True:
        rows = (await db.execute(query.offset(offset).limit(ALERT_PAGE_SIZE))).all()
        if not rows:
            break
        offset += len(rows)
        for profile, order, product, cached in rows:
            checked += 1
            esim_id, owner_id = profile.id, profile.beneficiary_id
            try:
                fresh = (cached is not None and cached.fetched_at is not None
                         and not cached.fetch_error and now - _as_dt(cached.fetched_at) < SNAPSHOT_MAX_AGE)
                # get_telemetry never raises for a supplier outage.
                telemetry = cached if fresh else await esim_telemetry_svc.get_telemetry(db, profile, product, order)
                snap = esim_telemetry_svc.serialize(telemetry, profile, product, order)
            except Exception as e:
                logger.warning("package_alert_snapshot_failed", esim_id=esim_id, error=str(e))
                continue
            for suffix, kind, title, body in alerts_for(snap, now):
                n = await create_and_send(
                    db, title=title, body=body, user_id=owner_id, kind=kind,
                    data={"type": "esim", "esim_id": esim_id},
                    esim_profile_id=esim_id, dedupe_key=f"{suffix}:{esim_id}",
                )
                if n is not None:
                    sent += 1
        if len(rows) < ALERT_PAGE_SIZE:
            break
    return {"checked": checked, "alerts": sent}
