"""What the AI assistant (ai_svc.py) is allowed to know - FR-C502-C505.

Deliberately plain keyword SQL, not semantic/vector search (see
D:\\eSim\\docs\\Architecture.md "AI assistant" and DECISIONS.md,
2026-11-29): the user explicitly said a vector DB/embedding model is more
than this needs - fetching details straight from the database is enough.

No cross-ticket knowledge mining either (Rules.md): the only context the
AI ever sees is this ticket's own linked order, the public catalog, and
the staff-authored FAQ table.
"""
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Country, Product
from app.models.faq import FaqArticle
from app.models.order import ESIMProfile, Order
from app.models.support import SupportTicket
from app.services.supplier_settings_svc import get_enabled_suppliers, supplier_visible_filter


def _keywords(query: str) -> list[str]:
    """Short words ("my", "an", "is") are dropped - matching them against
    anything is noise, not signal. The cap keeps a long rambling message
    from building an enormous WHERE clause, but is generous (20, not a
    handful) - capping from the front of the message would silently drop
    exactly the words a longer, more specific message needed matched
    (confirmed live while testing: a message with the product's own
    6-word title prefixed lost its actual keywords entirely under a
    tighter cap)."""
    return [w for w in (query or "").split() if len(w) >= 3][:20]


async def find_products(db: AsyncSession, query: str, *, country_slug: Optional[str] = None, limit: int = 5) -> list[Product]:
    """Keyword match against title/country name - same visibility rule
    `GET /catalog/products` already enforces (active, enabled supplier),
    not a new catalog read path. A product matches if ANY keyword hits
    (OR across words) - a customer's own phrasing ("my esim won't
    activate in Japan") includes plenty of words that will never appear
    in a product title, so requiring ALL of them to match would almost
    never return anything."""
    words = _keywords(query)
    if not words:
        return []
    enabled = await get_enabled_suppliers(db)
    conditions = [Product.title_en.ilike(f"%{w}%") for w in words] + [Country.name_en.ilike(f"%{w}%") for w in words]
    stmt = (
        select(Product)
        .join(Country, Product.country_id == Country.id)
        .where(
            Product.is_active == True,
            supplier_visible_filter(Product.supplier_reference, enabled),
            or_(*conditions),
        )
        .limit(limit)
    )
    if country_slug:
        stmt = stmt.where(Country.name_en.ilike(f"%{country_slug.replace('-', ' ')}%"))
    return (await db.execute(stmt)).scalars().all()


async def find_faq(db: AsyncSession, query: str, *, limit: int = 3) -> list[FaqArticle]:
    """Keyword match against the staff-authored FAQ table - same OR-
    across-words reasoning as find_products above."""
    words = _keywords(query)
    if not words:
        return []
    conditions = []
    for w in words:
        like = f"%{w}%"
        conditions += [FaqArticle.title.ilike(like), FaqArticle.body.ilike(like), FaqArticle.tags.ilike(like)]
    stmt = select(FaqArticle).where(FaqArticle.is_active == True, or_(*conditions)).limit(limit)
    return (await db.execute(stmt)).scalars().all()


async def ticket_order_context(db: AsyncSession, ticket: SupportTicket) -> Optional[dict]:
    """The ticket's own linked order - status/product/eSIM summary, the
    same fields GET /orders/{id} already exposes. Not a lookup of ANY
    order the customer owns - only the one this ticket actually names, so
    the AI never has to guess which purchase a message is about."""
    if not ticket.order_id:
        return None
    row = (await db.execute(
        select(Order)
        .where(Order.id == ticket.order_id)
        .join(Product, Order.product_id == Product.id)
    )).scalar_one_or_none()
    if not row:
        return None
    profile = (await db.execute(
        select(ESIMProfile).where(ESIMProfile.order_id == row.id)
    )).scalar_one_or_none()
    product = (await db.execute(select(Product).where(Product.id == row.product_id))).scalar_one_or_none()
    return {
        "order_no": row.order_no,
        "order_status": row.status.value,
        "product_title": product.title_en if product else None,
        "esim_status": profile.status.value if profile else None,
        "esim_activated_at": profile.activated_at.isoformat() if profile and profile.activated_at else None,
        "esim_expires_at": profile.expires_at.isoformat() if profile and profile.expires_at else None,
    }


async def build_context(db: AsyncSession, ticket: SupportTicket, message: str) -> str:
    """Assembles the above into one compact text block for the prompt -
    no ranking/relevance tier beyond the plain SQL filters (YAGNI; add
    one only if a real quality problem shows up - Architecture.md)."""
    parts: list[str] = []

    order = await ticket_order_context(db, ticket)
    if order:
        parts.append(
            "This ticket's linked order: "
            f"order {order['order_no']}, status {order['order_status']}, "
            f"package \"{order['product_title']}\", "
            f"eSIM status {order['esim_status'] or 'not yet provisioned'}"
            + (f", activated {order['esim_activated_at']}" if order['esim_activated_at'] else "")
            + (f", expires {order['esim_expires_at']}" if order['esim_expires_at'] else "") + "."
        )

    products = await find_products(db, message)
    if products:
        lines = [
            f"- {p.title_en}: {p.data_amount_gb}GB / {p.validity_days} days, "
            f"{p.retail_price} {p.currency}"
            for p in products
        ]
        parts.append("Matching packages in the catalog:\n" + "\n".join(lines))

    faqs = await find_faq(db, message)
    if faqs:
        lines = [f"- {a.title}: {a.body}" for a in faqs]
        parts.append("Relevant help articles:\n" + "\n".join(lines))

    return "\n\n".join(parts)
