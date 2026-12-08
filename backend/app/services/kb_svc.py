"""The AI assistant's tools - FR-C502-C505, FR-C513.

Each public function here is one tool ai_svc.py exposes to the model
(search_packages, get_my_orders, get_order, search_help). They return
plain JSON-able dicts the model reads, and every id in them is something
ai_svc later lets the model show as a card - so these functions are also
the allow-list for what the AI may share.

Still plain SQL, no vector DB / embedding model (DECISIONS.md,
2026-11-29). What changed (2026-11-29, FR-C513): the model now asks for
what it needs with structured arguments (a country's English name,
budget, data, days) instead of the service keyword-matching the raw
message - "বাংলাদেশের প্যাকেজ" or "Bangladeshi sim" never matched a
product title by keyword, but the model reliably turns both into
country="Bangladesh".

Order access is the ticket owner's OWN orders only (buyer or
beneficiary - the same rule esims.py's _load uses), never anyone else's,
and never for a guest ticket (Rules.md).
"""
import re
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.catalog import Country, Product
from app.models.esim_telemetry import ESIMTelemetry
from app.models.faq import FaqArticle
from app.models.order import ESIMProfile, Order
from app.services.supplier_settings_svc import get_enabled_suppliers, supplier_visible_filter

MAX_PACKAGES = 20
MAX_ORDERS = 10
GB = 1024 ** 3


def _slug(name: str) -> str:
    # Mirrors catalog.py's country_slug (services don't import from api/).
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def _site(path: str) -> str:
    return f"{settings.FRONTEND_BASE_URL.rstrip('/')}{path}"


def _num(value) -> Optional[float]:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _data_label(p: Product) -> str:
    if p.is_unlimited:
        return "Unlimited"
    gb = Decimal(str(p.data_amount_gb)).normalize()
    return f"{gb:f} GB"


def _keywords(query: str) -> list[str]:
    """Short words ("my", "an", "is") are dropped - noise, not signal.
    Capped generously: capping from the front of a longer message silently
    dropped exactly the words that mattered (confirmed while testing)."""
    return [w for w in (query or "").split() if len(w) >= 3][:20]


# --- Destinations -----------------------------------------------------------

_DEMONYM_SUFFIXES = ("ian", "ese", "ish", "an", "i")


async def _resolve_countries(db: AsyncSession, name: str) -> list[Country]:
    """Exact name/ISO code first, then a contains match, then the name with
    a demonym suffix stripped ("Bangladeshi" -> "Bangladesh"). The model
    normally passes the English country name already; this is the safety
    net for when it passes the customer's own word through."""
    needle = (name or "").strip()
    if not needle:
        return []
    base = select(Country).where(Country.is_active == True)  # noqa: E712
    exact = (await db.execute(base.where(or_(
        func.lower(Country.name_en) == needle.lower(),
        func.upper(Country.iso2) == needle.upper(),
        func.upper(Country.iso3) == needle.upper(),
    )))).scalars().all()
    if exact:
        return list(exact)
    candidates = [needle] + [needle[: -len(s)] for s in _DEMONYM_SUFFIXES
                             if needle.lower().endswith(s) and len(needle) - len(s) >= 4]
    for candidate in candidates:
        rows = (await db.execute(base.where(Country.name_en.ilike(f"%{candidate}%")).limit(5))).scalars().all()
        if rows:
            return list(rows)
    return []


async def _did_you_mean(db: AsyncSession, name: str) -> list[str]:
    prefix = (name or "").strip()[:3]
    if len(prefix) < 2:
        return []
    rows = (await db.execute(
        select(Country.name_en).where(Country.is_active == True, Country.name_en.ilike(f"{prefix}%"))  # noqa: E712
        .order_by(Country.name_en).limit(5)
    )).scalars().all()
    return list(rows)


# --- Tools ------------------------------------------------------------------

async def search_packages(
    db: AsyncSession, *, country: Optional[str] = None, query: Optional[str] = None,
    max_price_eur=None, min_data_gb=None, min_validity_days=None, max_validity_days=None,
    unlimited_only: bool = False, sort: str = "recommended", limit: int = MAX_PACKAGES,
) -> dict:
    """Packages a customer can buy right now - same visibility rule as the
    catalog's own listing (active product, active country, enabled
    supplier). For a destination, also includes regional packages that
    cover it (coverage_country_isos), marked as such. Prices are EUR:
    every stored amount is, even rows a supplier labels "USD"."""
    limit = max(1, min(int(limit or MAX_PACKAGES), MAX_PACKAGES))
    enabled = await get_enabled_suppliers(db)
    stmt = (
        select(Product, Country)
        .join(Country, Product.country_id == Country.id)
        .where(
            Product.is_active == True,  # noqa: E712
            Country.is_active == True,  # noqa: E712
            supplier_visible_filter(Product.supplier_reference, enabled),
        )
    )

    destination = None
    if country:
        countries = await _resolve_countries(db, country)
        if not countries:
            return {
                "error": f"No destination matched '{country}'.",
                "did_you_mean": await _did_you_mean(db, country),
            }
        ids = [c.id for c in countries]
        isos = [c.iso2.upper() for c in countries]
        # coverage_country_isos is "NO,RS,DE" - pad with commas so "BD"
        # can't match inside a longer code.
        covered = or_(*[
            func.concat(",", func.upper(Product.coverage_country_isos), ",").like(f"%,{iso},%")
            for iso in isos
        ])
        stmt = stmt.where(or_(Product.country_id.in_(ids), covered))
        destination = countries[0]
    elif query:
        words = _keywords(query)
        if words:
            stmt = stmt.where(or_(*(
                [Product.title_en.ilike(f"%{w}%") for w in words]
                + [Country.name_en.ilike(f"%{w}%") for w in words]
            )))

    if (v := _num(max_price_eur)) is not None:
        stmt = stmt.where(Product.retail_price <= v)
    if (v := _num(min_data_gb)) is not None:
        stmt = stmt.where(or_(Product.is_unlimited == True, Product.data_amount_gb >= v))  # noqa: E712
    if (v := _num(min_validity_days)) is not None:
        stmt = stmt.where(Product.validity_days >= v)
    if (v := _num(max_validity_days)) is not None:
        stmt = stmt.where(Product.validity_days <= v)
    if unlimited_only:
        stmt = stmt.where(Product.is_unlimited == True)  # noqa: E712

    order = {
        "price_asc": [Product.retail_price.asc()],
        "price_desc": [Product.retail_price.desc()],
        "data_desc": [Product.is_unlimited.desc(), Product.data_amount_gb.desc()],
        "validity_desc": [Product.validity_days.desc(), Product.retail_price.asc()],
    }.get(sort, [Product.is_featured.desc(), Product.retail_price.asc(), Product.data_amount_gb.asc()])
    # The destination's own packages before regional ones covering it.
    if destination is not None:
        order = [(Product.country_id != destination.id)] + order

    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await db.execute(stmt.order_by(*order).limit(limit))).all()
    packages = [{
        "id": p.id,
        "title": p.title_en,
        "destination": c.name_en,
        "regional": bool(p.coverage_country_isos) and (destination is None or p.country_id != destination.id),
        "data": _data_label(p),
        "validity_days": p.validity_days,
        "price_eur": f"{Decimal(str(p.retail_price)):.2f}",
        "recommended": bool(p.is_featured),
    } for p, c in rows]

    result = {"total_found": total, "showing": len(packages), "packages": packages}
    if destination is not None:
        result["destination"] = destination.name_en
        result["destination_page"] = _site(f"/explore/{_slug(destination.name_en)}")
    return result


async def _order_summary(db: AsyncSession, order: Order, product: Optional[Product], country: Optional[Country]) -> dict:
    profile = (await db.execute(select(ESIMProfile).where(ESIMProfile.order_id == order.id))).scalar_one_or_none()
    esim = None
    if profile:
        telemetry = (await db.execute(
            select(ESIMTelemetry).where(ESIMTelemetry.esim_profile_id == profile.id)
        )).scalar_one_or_none()
        esim = {
            "status": profile.status.value,
            "activated_at": profile.activated_at.date().isoformat() if profile.activated_at else None,
            "expires_at": profile.expires_at.date().isoformat() if profile.expires_at else None,
            "page": _site(f"/my-esims/{profile.id}"),
        }
        if telemetry:
            esim["data_used_gb"] = round((telemetry.data_used_bytes or 0) / GB, 2)
            if telemetry.total_volume_bytes:
                esim["data_total_gb"] = round(telemetry.total_volume_bytes / GB, 2)
            esim["usage_checked_at"] = telemetry.fetched_at.isoformat() if telemetry.fetched_at else None
    return {
        "id": order.id,
        "order_no": order.order_no,
        "placed_at": order.created_at.date().isoformat() if order.created_at else None,
        "status": order.status.value,
        "package": product.title_en if product else None,
        "destination": country.name_en if country else None,
        "total_eur": f"{Decimal(str(order.total_amount)):.2f}",
        "esim": esim,
    }


def _owned_by(user_id: str):
    return or_(Order.buyer_id == user_id, Order.beneficiary_id == user_id)


async def get_my_orders(db: AsyncSession, user_id: Optional[str], *, limit: int = 5) -> dict:
    """The ticket owner's own orders, newest first."""
    if not user_id:
        return {"error": "The customer is not signed in, so their orders can't be looked up. "
                         "Ask them to sign in (their chat moves with them)."}
    limit = max(1, min(int(limit or 5), MAX_ORDERS))
    rows = (await db.execute(
        select(Order, Product, Country)
        .outerjoin(Product, Order.product_id == Product.id)
        .outerjoin(Country, Product.country_id == Country.id)
        .where(_owned_by(user_id))
        .order_by(Order.created_at.desc())
        .limit(limit)
    )).all()
    total = (await db.execute(select(func.count(Order.id)).where(_owned_by(user_id)))).scalar_one()
    return {
        "total_orders": total,
        "orders": [await _order_summary(db, o, p, c) for o, p, c in rows],
    }


async def get_order(db: AsyncSession, user_id: Optional[str], order_ref: str) -> dict:
    """One of the ticket owner's own orders, by order number (or id). Never
    another customer's - an order they don't own looks exactly like one
    that doesn't exist."""
    if not user_id:
        return {"error": "The customer is not signed in, so their orders can't be looked up."}
    ref = (order_ref or "").strip()
    if not ref:
        return {"error": "No order number given."}
    row = (await db.execute(
        select(Order, Product, Country)
        .outerjoin(Product, Order.product_id == Product.id)
        .outerjoin(Country, Product.country_id == Country.id)
        .where(_owned_by(user_id), or_(func.upper(Order.order_no) == ref.upper(), Order.id == ref))
    )).first()
    if not row:
        return {"error": f"No order '{ref}' on this customer's account."}
    return {"order": await _order_summary(db, *row)}


def faq_tags(article: FaqArticle) -> list[str]:
    """`tags` is stored as free text, comma-separated (models/faq.py)."""
    return [t.strip() for t in (article.tags or "").split(",") if t.strip()]


async def list_public_faq(db: AsyncSession, *, q: Optional[str] = None, tag: Optional[str] = None) -> list[dict]:
    """FR-M04: the public FAQ read. Active articles only, ordered by title -
    FaqArticle has no admin-set order to follow (DECISIONS.md 2026-12-08).
    `q` matches title, body or tags (case-insensitive); `tag` is an exact
    tag match, done after splitting so "data" doesn't match "data-roaming"."""
    stmt = select(FaqArticle).where(FaqArticle.is_active == True)  # noqa: E712
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(FaqArticle.title.ilike(like), FaqArticle.body.ilike(like), FaqArticle.tags.ilike(like)))
    rows = (await db.execute(stmt.order_by(FaqArticle.title.asc()))).scalars().all()
    wanted = (tag or "").strip().lower()
    out = []
    for a in rows:
        tags = faq_tags(a)
        if wanted and wanted not in (t.lower() for t in tags):
            continue
        out.append({"id": a.id, "title": a.title, "body": a.body, "tags": tags})
    return out


async def find_faq(db: AsyncSession, query: str, *, limit: int = 3) -> list[FaqArticle]:
    """Keyword match against the staff-authored FAQ table - any keyword
    hitting title/body/tags counts (OR), since natural phrasing rarely
    shares every word with an article."""
    words = _keywords(query)
    if not words:
        return []
    conditions = []
    for w in words:
        like = f"%{w}%"
        conditions += [FaqArticle.title.ilike(like), FaqArticle.body.ilike(like), FaqArticle.tags.ilike(like)]
    stmt = select(FaqArticle).where(FaqArticle.is_active == True, or_(*conditions)).limit(limit)  # noqa: E712
    return (await db.execute(stmt)).scalars().all()


async def search_help(db: AsyncSession, query: str) -> dict:
    articles = await find_faq(db, query, limit=3)
    return {"articles": [{"title": a.title, "answer": a.body} for a in articles]}
