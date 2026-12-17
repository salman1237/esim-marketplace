"""FR-C502-C505/C513: the AI assistant's tools. Plain SQL, no vector DB -
the model passes structured arguments (a country's English name,
budget, data, days) and these functions do the lookup.
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models.catalog import Country, Product
from app.models.faq import FaqArticle
from app.models.order import ESIMProfile, ESIMStatus, Order, OrderStatus, PaymentMethod
from app.services import kb_svc
from conftest import create_test_product, register_and_login

pytestmark = pytest.mark.asyncio


async def _country_of(db_session, product: Product) -> Country:
    return await db_session.get(Country, product.country_id)


async def _extra_product(db_session, country: Country, *, price: str, data: str = "5.0", days: int = 30,
                         unlimited: bool = False, active: bool = True, coverage: str | None = None,
                         country_id: int | None = None) -> Product:
    p = Product(
        country_id=country_id or country.id, title_en=f"Extra {uuid.uuid4().hex[:6]}",
        data_amount_gb=Decimal(data), validity_days=days, cost_price=Decimal("1.0"),
        retail_price=Decimal(price), currency="USD", is_active=active, is_unlimited=unlimited,
        coverage_country_isos=coverage,
    )
    db_session.add(p)
    await db_session.commit()
    await db_session.refresh(p)
    return p


async def _order(db_session, user_id: str, product: Product, *, status=OrderStatus.COMPLETED, age_days: int = 0) -> Order:
    order = Order(
        order_no=f"ORD-TEST-{uuid.uuid4().hex[:10].upper()}",
        buyer_id=user_id, beneficiary_id=user_id, product_id=product.id,
        total_amount=product.retail_price, currency="EUR",
        payment_method=PaymentMethod.WALLET, status=status,
        created_at=datetime.now(timezone.utc) - timedelta(days=age_days),
    )
    db_session.add(order)
    await db_session.commit()
    await db_session.refresh(order)
    return order


# --- search_packages --------------------------------------------------------

async def test_search_by_country_name_returns_every_package_for_it(client, db_session):
    product = await create_test_product(db_session)
    country = await _country_of(db_session, product)
    second = await _extra_product(db_session, country, price="2.00")

    result = await kb_svc.search_packages(db_session, country=country.name_en)
    assert result["destination"] == country.name_en
    assert result["total_found"] == 2
    assert {p["id"] for p in result["packages"]} == {product.id, second.id}
    assert result["destination_page"].endswith(f"/explore/{kb_svc._slug(country.name_en)}")


async def test_search_resolves_iso_code_and_demonym_forms(client, db_session):
    product = await create_test_product(db_session)
    country = await _country_of(db_session, product)

    by_iso = await kb_svc.search_packages(db_session, country=country.iso2.lower())
    assert [p["id"] for p in by_iso["packages"]] == [product.id]

    # "Bangladeshi" -> "Bangladesh": a demonym suffix stripped as a fallback.
    by_demonym = await kb_svc.search_packages(db_session, country=country.name_en + "i")
    assert [p["id"] for p in by_demonym["packages"]] == [product.id]


async def test_search_includes_regional_packages_covering_the_country_after_its_own(client, db_session):
    product = await create_test_product(db_session)
    country = await _country_of(db_session, product)
    region_owner = await create_test_product(db_session)
    regional = await _extra_product(
        db_session, country, price="1.00", coverage=f"XX,{country.iso2},YY",
        country_id=region_owner.country_id,
    )

    result = await kb_svc.search_packages(db_session, country=country.name_en)
    ids = [p["id"] for p in result["packages"]]
    assert ids == [product.id, regional.id]  # own country first, even though the regional one is cheaper
    assert result["packages"][1]["regional"] is True
    assert result["packages"][0]["regional"] is False


async def test_search_filters_and_sorting(client, db_session):
    product = await create_test_product(db_session, price=Decimal("9.99"))
    country = await _country_of(db_session, product)
    cheap = await _extra_product(db_session, country, price="3.00", days=7)
    unlimited = await _extra_product(db_session, country, price="20.00", unlimited=True)

    under_5 = await kb_svc.search_packages(db_session, country=country.name_en, max_price_eur=5)
    assert [p["id"] for p in under_5["packages"]] == [cheap.id]

    only_unlimited = await kb_svc.search_packages(db_session, country=country.name_en, unlimited_only=True)
    assert [p["id"] for p in only_unlimited["packages"]] == [unlimited.id]
    assert only_unlimited["packages"][0]["data"] == "Unlimited"

    long_ones = await kb_svc.search_packages(db_session, country=country.name_en, min_validity_days=15)
    assert cheap.id not in [p["id"] for p in long_ones["packages"]]

    priciest_first = await kb_svc.search_packages(db_session, country=country.name_en, sort="price_desc")
    assert priciest_first["packages"][0]["id"] == unlimited.id


async def test_search_never_returns_inactive_packages_and_prices_are_eur(client, db_session):
    product = await create_test_product(db_session)
    country = await _country_of(db_session, product)
    await _extra_product(db_session, country, price="1.00", active=False)

    result = await kb_svc.search_packages(db_session, country=country.name_en)
    assert [p["id"] for p in result["packages"]] == [product.id]
    # The row says currency "USD" in places; the stored amount is EUR
    # (CLAUDE.md hard constraint) and that's what the tool reports.
    assert "price_eur" in result["packages"][0]


async def test_unknown_country_says_so_and_suggests(client, db_session):
    suffix = uuid.uuid4().hex[:6]
    country = Country(id=int(uuid.uuid4().int % 1_000_000_000), iso2=f"Q{suffix.upper()}",
                      name_en=f"Qzx{suffix}land", is_active=True)
    db_session.add(country)
    await db_session.commit()

    result = await kb_svc.search_packages(db_session, country="Zzzzland")
    assert "error" in result and result.get("packages") is None

    near_miss = await kb_svc.search_packages(db_session, country="Qzxqqqq")
    assert "error" in near_miss
    assert country.name_en in near_miss["did_you_mean"]


# --- orders -----------------------------------------------------------------

async def test_orders_need_a_signed_in_customer(client, db_session):
    assert "error" in await kb_svc.get_my_orders(db_session, None)
    assert "error" in await kb_svc.get_order(db_session, None, "ORD-ANY")


async def test_my_orders_are_only_my_own_newest_first(client, db_session):
    me = await register_and_login(client, "kbordersme")
    someone_else = await register_and_login(client, "kbordersother")
    product = await create_test_product(db_session)
    older = await _order(db_session, me["user_id"], product, age_days=3)
    newer = await _order(db_session, me["user_id"], product, status=OrderStatus.PROCESSING)
    await _order(db_session, someone_else["user_id"], product)

    result = await kb_svc.get_my_orders(db_session, me["user_id"])
    assert result["total_orders"] == 2
    assert [o["id"] for o in result["orders"]] == [newer.id, older.id]
    assert result["orders"][0]["status"] == "PROCESSING"

    latest = await kb_svc.get_my_orders(db_session, me["user_id"], limit=1)
    assert [o["id"] for o in latest["orders"]] == [newer.id]


async def test_get_order_by_number_includes_esim_status_and_never_shows_another_customers(client, db_session):
    me = await register_and_login(client, "kbgetorderme")
    other = await register_and_login(client, "kbgetorderother")
    product = await create_test_product(db_session)
    mine = await _order(db_session, me["user_id"], product)
    db_session.add(ESIMProfile(order_id=mine.id, beneficiary_id=me["user_id"], status=ESIMStatus.ACTIVE))
    await db_session.commit()
    theirs = await _order(db_session, other["user_id"], product)

    found = await kb_svc.get_order(db_session, me["user_id"], mine.order_no.lower())
    assert found["order"]["id"] == mine.id
    assert found["order"]["esim"]["status"] == "ACTIVE"
    assert "/my-esims/" in found["order"]["esim"]["page"]

    assert "error" in await kb_svc.get_order(db_session, me["user_id"], theirs.order_no)


# --- help articles ----------------------------------------------------------

async def test_search_help_matches_any_keyword_and_skips_inactive(client, db_session):
    db_session.add_all([
        FaqArticle(title="eSIM not activating", body="Toggle airplane mode.", tags="activation", is_active=True),
        FaqArticle(title="Draft activation note", body="Not ready.", tags="", is_active=False),
    ])
    await db_session.commit()

    result = await kb_svc.search_help(db_session, "my esim won't activate")
    assert [a["title"] for a in result["articles"]] == ["eSIM not activating"]
    assert (await kb_svc.search_help(db_session, "zzzznonexistent"))["articles"] == []
