"""A Day Pass bought for any number of days - FR-M02.

eSIM Access prices a Day Pass for any periodNum 1-365 (confirmed bands in
esimaccess_adapter). The catalog only lists two synced variants per
package (DAY_PASS_VARIANT_DAYS), so this prices the others - always through
catalog_parsing.day_pass_variant, the same function the sync uses, so the
quote, the checkout charge and the synced rows can never disagree.

The server always recomputes the price; a client never sends one.
"""
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Product
from app.models.order import Order
from app.services.catalog_parsing import day_pass_gb_label, day_pass_variant
from app.services.pricing_svc import get_selling_profit_pct

MIN_DAYS = 1
# The last confirmed discount band (esimaccess_adapter._DAY_PASS_BANDS).
MAX_DAYS = 365


class DayPassError(Exception):
    """The product can't be bought for that many days - surfaced as a 400."""


@dataclass(frozen=True)
class DayPassQuote:
    product_id: str
    days: int
    total_data_gb: Decimal
    cost_price: Decimal
    retail_price: Decimal


async def quote(db: AsyncSession, product: Product, days: int) -> DayPassQuote:
    if product.supplier_period_num is None:
        raise DayPassError("This package isn't a Day Pass, so it can only be bought as listed.")
    # Only eSIM Access takes a period at order time (esim/order periodNum).
    # VivaPe's create-transaction has no period field at all
    # (vivape_adapter.create_transaction), so a VivaPe product is only ever
    # its own synced period.
    if product.supplier_reference != "esimaccess":
        raise DayPassError(f"This package can only be bought for its own {product.validity_days} days.")
    if not isinstance(days, int) or not (MIN_DAYS <= days <= MAX_DAYS):
        raise DayPassError(f"Choose between {MIN_DAYS} and {MAX_DAYS} days.")
    if product.supplier_daily_price_scaled is None or product.supplier_daily_volume_bytes is None:
        # Filled by the eSIM Access catalog sync (every startup and every few
        # hours); a row the sync hasn't refreshed since FR-M02 shipped has no
        # daily terms to price from, and nothing here guesses them.
        raise DayPassError("This Day Pass can't be priced for other durations yet. Please try again later.")
    terms = day_pass_variant(
        product.supplier_daily_price_scaled, product.supplier_daily_volume_bytes, days,
        await get_selling_profit_pct(db),
    )
    return DayPassQuote(
        product_id=product.id, days=days, total_data_gb=terms["data_amount_gb"],
        cost_price=terms["cost_price"], retail_price=terms["retail_price"],
    )


async def checkout_terms(
    db: AsyncSession, product: Product, days: Optional[int],
) -> tuple[Decimal, Decimal, Optional[DayPassQuote]]:
    """(list price, cost, quote) for a checkout. No `days` = the product as
    listed, exactly as before FR-M02. Both checkout paths (wallet and
    ShurjoPay) call this, so neither can price a Day Pass differently."""
    if days is None:
        return Decimal(str(product.retail_price)), product.cost_price, None
    q = await quote(db, product, days)
    return q.retail_price, q.cost_price, q


def apply_to_order(order: Order, q: Optional[DayPassQuote]) -> None:
    if q is not None:
        order.day_pass_days = q.days
        order.day_pass_total_gb = q.total_data_gb


_TITLE_TAIL = re.compile(r"\s+\S+GB\s+\d+Days$")


def day_pass_title(product_title: str, total_gb: Decimal, days: int) -> str:
    """"Bangladesh 3.42GB 7Days" bought for 30 days -> "Bangladesh 14.65GB
    30Days" (the synced title's own pattern, catalog_parsing)."""
    tail = f" {day_pass_gb_label(total_gb)}GB {days}Days"
    if _TITLE_TAIL.search(product_title or ""):
        return _TITLE_TAIL.sub(tail, product_title)
    return f"{product_title} ({days} days)"


class _OrderPlan:
    """The product as this order bought it: a custom-days Day Pass shows the
    order's own days, data and title; every other attribute (supplier,
    package code, ids...) passes straight through to the product."""

    def __init__(self, order: Order, product: Product):
        self._product = product
        self.validity_days = order.day_pass_days
        self.data_amount_gb = order.day_pass_total_gb
        self.title_en = day_pass_title(product.title_en, order.day_pass_total_gb, order.day_pass_days)
        self.is_unlimited = product.is_unlimited

    def __getattr__(self, name):
        return getattr(self._product, name)


def plan_for(order: Optional[Order], product: Product):
    """Use in place of `product` wherever an order's package is DISPLAYED
    (My eSIMs, the eSIM status / tracking page, the delivery email)."""
    if order is None or not order.day_pass_days:
        return product
    return _OrderPlan(order, product)
