import asyncio
import uuid
import structlog
from decimal import Decimal
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from app.core.rate_limit import limiter
from sqlalchemy import select
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.security import get_password_hash
from app.models.user import User, UserRole, UserStatus
from app.models.settings import PlatformSetting, CurrencyRate, Language, Translation
from app.services.ledger_svc import LedgerService
from app.services.currency_svc import CurrencyService
from app.services.catalog_sync_svc import sync_vivape_catalog, sync_esimaccess_catalog
from app.services.supplier_settings_svc import any_vivape_supplier_enabled
from app.services.webhook_svc import retry_failed_webhooks
from app.services.order_fulfilment import recover_stuck_orders
from app.services.trip_feedback_svc import send_due_trip_feedback_reminders
from app.services import push_svc
from app.core.seed_translations import SHIPPED_LOCALE_CODES, PLACEHOLDER_LANGUAGES, load_shipped_translations, flatten, EN_TRANSLATIONS
from app.core.logging import configure_logging, get_logger
from app.api.v1 import api_v1_router

configure_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Schema is managed by Alembic migrations (run via entrypoint.sh before
    # this process starts), not by the app itself — see backend/alembic/.

    # Seed initial Super Admin, platform settings, currencies, and languages
    async with AsyncSessionLocal() as db:
        # Super Admin
        sa_res = await db.execute(select(User).where(User.email == "superadmin@esim.local"))
        sa = sa_res.scalar_one_or_none()
        if not sa:
            sa = User(
                email="superadmin@esim.local",
                username="superadmin",
                hashed_password=get_password_hash("SuperAdmin2026!"),
                role=UserRole.SUPER_ADMIN,
                status=UserStatus.ACTIVE,
                full_name="Platform Super Admin"
            )
            db.add(sa)
            await db.commit()
            await db.refresh(sa)
            await LedgerService.ensure_wallets_for_user(db, sa.id, sa.role)
            logger.warning("seeded_default_super_admin", email="superadmin@esim.local")

        # Default Settings
        default_settings = [
            ("platform_name", "eSIM Global"),
            ("tagline_en", "Instant Global eSIM Data in 200+ Destinations"),
            ("tagline_bn", "২০০+ দেশে ইন্সট্যান্ট গ্লোবাল ই-সিম ইন্টারনেট ডাটা"),
            ("support_phone", "+880 1700-000000"),
            ("support_email", "support@esim.local"),
            ("support_whatsapp", "+880 1700-000000"),
            ("default_currency", "EUR"),
            ("maintenance_mode", False)
        ]
        for k, v in default_settings:
            res = await db.execute(select(PlatformSetting).where(PlatformSetting.key == k))
            if not res.scalar_one_or_none():
                db.add(PlatformSetting(key=k, value=v, is_public=True))

        # Default Languages — shipped with real hand-authored strings
        shipped_langs = [
            ("en", "English", "English", "🇺🇸", False),
            ("bn", "Bangla", "বাংলা", "🇧🇩", False),
            ("ar", "Arabic", "العربية", "🇸🇦", True),
            ("es", "Spanish", "Español", "🇪🇸", False),
        ]
        for code, name, native, flag, rtl in shipped_langs:
            res = await db.execute(select(Language).where(Language.code == code))
            if not res.scalar_one_or_none():
                db.add(Language(code=code, name=name, native_name=native, flag_emoji=flag, is_active=True, is_rtl=rtl))
            if code != "en":
                t_res = await db.execute(select(Translation.id).where(Translation.language_code == code).limit(1))
                if not t_res.scalar_one_or_none():
                    for namespace, key, value in load_shipped_translations(code):
                        db.add(Translation(language_code=code, namespace=namespace, key=key, value=value, is_machine_translated=False))

        # Additional plan-listed languages without hand-authored strings yet:
        # seeded active with English placeholder text (flagged
        # is_machine_translated=True) so they're usable immediately rather
        # than blank, pending a Super Admin auto-translate/edit pass.
        for code, name, native, flag, rtl in PLACEHOLDER_LANGUAGES:
            res = await db.execute(select(Language).where(Language.code == code))
            if not res.scalar_one_or_none():
                db.add(Language(code=code, name=name, native_name=native, flag_emoji=flag, is_active=True, is_rtl=rtl))
                for namespace, key, value in flatten(EN_TRANSLATIONS):
                    db.add(Translation(language_code=code, namespace=namespace, key=key, value=value, is_machine_translated=True))

        # Default Currency Rates - per 1 EUR, the base currency. Only used
        # until the first live sync replaces them.
        rates = [
            ("EUR", Decimal("1.0"), False),
            ("USD", Decimal("1.1587"), False),
            ("BDT", Decimal("142.10"), False),
            ("GBP", Decimal("0.8586"), False),
            ("AED", Decimal("4.2549"), False),
            ("SAR", Decimal("4.3453"), False),
            ("THB", Decimal("38.47"), False),
            ("SGD", Decimal("1.4728"), False)
        ]
        for c_code, r_val, ov in rates:
            res = await db.execute(select(CurrencyRate).where(CurrencyRate.currency_code == c_code))
            if not res.scalar_one_or_none():
                db.add(CurrencyRate(currency_code=c_code, rate_to_base=r_val, is_manual_override=ov, source="AUTO_API"))

        await db.commit()

    scheduler = AsyncIOScheduler()
    # The whole scheduler block below (job registration AND the
    # fire-once-at-startup background tasks) is real work: it hits
    # VivaPe/eSIM Access, recovers orders, retries webhooks. A test run
    # constructs this app's lifespan once per TestClient `with` block
    # (e.g. any WebSocket test - see tests/test_support_chat_ws.py), and
    # each fire-and-forget asyncio.create_task() can outlive that block's
    # own short-lived portal thread once it exits, leaving an orphaned
    # AsyncSessionLocal() connection idle-in-transaction - confirmed live
    # while building the chat feature: these held locks that eventually
    # deadlocked a later test's schema reset. No test anywhere in this
    # suite needs real background jobs to run, so skip the whole block in
    # the test environment rather than let every future WS/lifespan test
    # inherit this same failure mode.
    if settings.ENVIRONMENT != "test" and settings.CATALOG_SYNC_INTERVAL_HOURS > 0:
        async def _scheduled_catalog_sync():
            async with AsyncSessionLocal() as db:
                try:
                    # No VivaPe supplier enabled -> don't pull its catalog
                    # back in (see any_vivape_supplier_enabled).
                    if not await any_vivape_supplier_enabled(db):
                        logger.info("scheduled_catalog_sync_skipped", reason="no VivaPe supplier enabled")
                        return
                    result = await sync_vivape_catalog(db)
                    logger.info("scheduled_catalog_sync_completed", **result)
                except Exception as e:
                    # A failed sync (VivaPe down, network blip) must not
                    # crash the scheduler - just log and let the next
                    # scheduled run try again.
                    logger.warning("scheduled_catalog_sync_failed", error=str(e))

        scheduler.add_job(
            _scheduled_catalog_sync, "interval",
            hours=settings.CATALOG_SYNC_INTERVAL_HOURS,
            id="vivape_catalog_sync", max_instances=1,
        )

        async def _scheduled_esimaccess_catalog_sync():
            async with AsyncSessionLocal() as db:
                try:
                    result = await sync_esimaccess_catalog(db)
                    logger.info("scheduled_esimaccess_catalog_sync_completed", **result)
                except Exception as e:
                    # Same reasoning as VivaPe's job above: a failed sync
                    # (eSIM Access down, network blip) must not crash the
                    # scheduler - log and let the next run try again. A
                    # separate try/except per supplier also means one
                    # supplier being down can never stop the other's sync
                    # from running.
                    logger.warning("scheduled_esimaccess_catalog_sync_failed", error=str(e))

        scheduler.add_job(
            _scheduled_esimaccess_catalog_sync, "interval",
            hours=settings.CATALOG_SYNC_INTERVAL_HOURS,
            id="esimaccess_catalog_sync", max_instances=1,
        )

        scheduler.start()
        logger.info("catalog_sync_scheduler_started", interval_hours=settings.CATALOG_SYNC_INTERVAL_HOURS)
        # APScheduler's interval trigger only fires after a full interval
        # has elapsed, not on registration - without this, a deploy would
        # otherwise wait up to CATALOG_SYNC_INTERVAL_HOURS before the
        # catalog ever refreshed automatically. Backgrounded so a slow
        # VivaPe/eSIM Access response doesn't delay the app's own
        # startup/health check.
        asyncio.create_task(_scheduled_catalog_sync())
        asyncio.create_task(_scheduled_esimaccess_catalog_sync())

    if settings.ENVIRONMENT != "test":
        async def _scheduled_webhook_retry():
            async with AsyncSessionLocal() as db:
                try:
                    result = await retry_failed_webhooks(db)
                    if result["retried"]:
                        logger.info("scheduled_webhook_retry_completed", **result)
                except Exception as e:
                    logger.warning("scheduled_webhook_retry_failed", error=str(e))

        scheduler.add_job(
            _scheduled_webhook_retry, "interval", minutes=5,
            id="partner_webhook_retry_sweep", max_instances=1,
        )

        async def _scheduled_order_recovery():
            try:
                result = await recover_stuck_orders()
                if any(result.values()):
                    logger.info("scheduled_order_recovery_completed", **result)
            except Exception as e:
                logger.warning("scheduled_order_recovery_failed", error=str(e))

        scheduler.add_job(
            _scheduled_order_recovery, "interval", minutes=2,
            id="stuck_order_recovery", max_instances=1,
        )
        # Also once at startup: a deploy is exactly the event that kills
        # in-flight background provisioning tasks.
        asyncio.create_task(_scheduled_order_recovery())

        async def _scheduled_trip_feedback():
            async with AsyncSessionLocal() as db:
                try:
                    result = await send_due_trip_feedback_reminders(db)
                    if result["candidates"]:
                        logger.info("scheduled_trip_feedback_completed", **result)
                except Exception as e:
                    logger.warning("scheduled_trip_feedback_failed", error=str(e))

        # Every 6 hours is frequent enough that the 36-hour lookback window
        # (REMINDER_WINDOW in trip_feedback_svc) comfortably overlaps runs,
        # without emailing anyone within hours of their trip actually ending.
        scheduler.add_job(
            _scheduled_trip_feedback, "interval", hours=6,
            id="trip_feedback_reminder", max_instances=1,
        )

        async def _scheduled_package_alerts():
            async with AsyncSessionLocal() as db:
                try:
                    result = await push_svc.send_package_alerts(db)
                    if result["alerts"]:
                        logger.info("scheduled_package_alerts_completed", **result)
                except Exception as e:
                    logger.warning("scheduled_package_alerts_failed", error=str(e))

        # FR-N03: hourly is fine-grained enough for "expires in 1 day" /
        # "20 % data left"; each alert fires once (push_svc dedupe_key).
        scheduler.add_job(
            _scheduled_package_alerts, "interval", hours=1,
            id="package_push_alerts", max_instances=1,
        )

        if not scheduler.running:
            scheduler.start()

    yield

    if scheduler.running:
        scheduler.shutdown(wait=False)

app = FastAPI(
    title="eSIM Marketplace API",
    description="Backend API for Global eSIM Marketplace Platform",
    version="1.0.0",
    lifespan=lifespan
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

# CORS — explicit origin allowlist (required when allow_credentials=True;
# a "*" wildcard combined with credentials is both spec-invalid and a
# cross-site credential exposure).
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Correlation ID Middleware — binds X-Request-ID into structlog's
# contextvars so every log line emitted while handling this request
# (including from services called deep in the stack) carries it.
@app.middleware("http")
async def add_correlation_id(request: Request, call_next):
    correlation_id = request.headers.get("X-Request-ID", str(uuid.uuid4()))
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id=correlation_id)
    response = await call_next(request)
    response.headers["X-Request-ID"] = correlation_id
    return response

# Include Routers
app.include_router(api_v1_router)


def _bearer_openapi():
    """Swagger (/docs) shows a plain "paste your token" Authorize box.

    Docs only: runtime auth is unchanged (oauth2_scheme / the partner scheme
    still read the same `Authorization: Bearer` header). FastAPI's default
    OAuth2 "password" scheme made Swagger's Authorize dialog POST a form to
    /auth/login, which takes JSON, so it always failed with 422; and both
    schemes shared one name, so partner tokens couldn't be entered at all.
    Get a token from POST /api/v1/auth/login (user/staff) or
    POST /api/v1/partner/auth/token (reseller API key), then paste it.
    """
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    schema = get_openapi(
        title=app.title, version=app.version,
        description=app.description, routes=app.routes,
    )
    schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
    old = set(schemes)
    schemes.clear()
    schemes["BearerToken"] = {
        "type": "http", "scheme": "bearer", "bearerFormat": "JWT",
        "description": "Paste the access_token from POST /api/v1/auth/login "
                       "(user or staff) or POST /api/v1/partner/auth/token "
                       "(reseller API key).",
    }
    for path_item in schema.get("paths", {}).values():
        for op in path_item.values():
            if not isinstance(op, dict) or "security" not in op:
                continue
            if any(name in old for req in op["security"] for name in req):
                op["security"] = [{"BearerToken": []}]
    app.openapi_schema = schema
    return schema


app.openapi = _bearer_openapi

# Serves admin-uploaded branding assets (logo/favicon) from the uploads_data
# volume — mounted under /api/v1 so it rides the same Dokploy/Traefik path
# rule as the rest of the API instead of needing a separate route.
import os
os.makedirs(settings.UPLOADS_DIR, exist_ok=True)
app.mount("/api/v1/uploads", StaticFiles(directory=settings.UPLOADS_DIR), name="uploads")

@app.get("/health", tags=["Health"])
async def health_check():
    return {
        "status": "healthy",
        "service": "esim-api",
        "version": "1.0.0"
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
