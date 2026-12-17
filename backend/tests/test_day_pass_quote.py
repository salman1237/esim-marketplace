"""FR-M02: GET /catalog/products/{id}/day-pass-quote?days=N.

Products come from the real eSIM Access catalog sync run on a fake feed -
the same way beta gets them - so "the quote matches the synced price" is
tested against the sync job itself. Expected prices use an independent
copy of the confirmed band table, not the code under test.
"""
from decimal import ROUND_HALF_UP, Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select

from app.models.catalog import Product
from app.models.settings import PlatformSetting
from app.services.catalog_sync_svc import sync_esimaccess_catalog
from app.services.pricing_svc import SELLING_PROFIT_KEY, get_selling_profit_pct, set_selling_profit_pct
from conftest import create_test_product, register_and_login

pytestmark = pytest.mark.asyncio

DAILY_PRICE_SCALED = 6500          # $0.65/day in eSIM Access's x10,000 encoding
DAILY_VOLUME_BYTES = 524_288_000   # 500 MB/day
# Independent copy of the confirmed bands (esimaccess_adapter._DAY_PASS_BANDS).
BANDS = [(4, Decimal("0.96")), (9, Decimal("0.92")), (19, Decimal("0.89")), (29, Decimal("0.85")), (365, Decimal("0.82"))]


def expected(days: int, profit_pct: Decimal = Decimal("25")) -> tuple[Decimal, Decimal]:
    share = next(s for upper, s in BANDS if days <= upper)
    cost = Decimal(int(Decimal(DAILY_PRICE_SCALED) * days * share)) / Decimal(10000)
    retail = (cost * (1 + profit_pct / 100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    gb = (Decimal(DAILY_VOLUME_BYTES) / Decimal(1024 ** 3) * days).quantize(Decimal("0.01"))
    return retail, gb


def _raw_day_pass(code="DPTEST1", iso2="ZQ", data_type=2):
    return {
        "packageCode": code, "name": f"{iso2} 500MB/Day", "price": DAILY_PRICE_SCALED,
        "volume": DAILY_VOLUME_BYTES, "dataType": data_type, "duration": 1, "durationUnit": "DAY",
        "location": iso2, "locationCode": iso2, "ipExport": iso2,
        "locationNetworkList": [{"locationName": "Zqland"}],
    }


async def _synced_day_pass(db_session, code="DPTEST1") -> dict:
    """{period_num: Product} for the synced 7- and 15-day rows."""
    with patch("app.services.catalog_sync_svc.ESIMAccessAdapter.list_packages",
               new=AsyncMock(return_value=[_raw_day_pass(code)])):
        await sync_esimaccess_catalog(db_session)
    rows = (await db_session.execute(
        select(Product).where(Product.supplier_package_code == code)
    )).scalars().all()
    return {p.supplier_period_num: p for p in rows}


async def _quote(client, product_id, days):
    return await client.get(f"/api/v1/catalog/products/{product_id}/day-pass-quote", params={"days": days})


async def test_sync_stores_the_daily_terms(client, db_session):
    rows = await _synced_day_pass(db_session)
    assert set(rows) == {7, 15}
    for p in rows.values():
        assert p.supplier_daily_price_scaled == DAILY_PRICE_SCALED
        assert p.supplier_daily_volume_bytes == DAILY_VOLUME_BYTES


@pytest.mark.parametrize("days", [1, 4, 5, 9, 10, 19, 20, 29, 30, 365])
async def test_quote_at_every_band_boundary(client, db_session, days):
    rows = await _synced_day_pass(db_session)
    res = await _quote(client, rows[7].id, days)
    assert res.status_code == 200, res.text
    body = res.json()
    retail, gb = expected(days)
    assert body["product_id"] == rows[7].id
    assert body["days"] == days
    assert Decimal(body["retail_price"]) == retail
    assert Decimal(body["total_data_gb"]) == gb
    assert body["currency"] == "EUR"


async def test_quote_for_a_synced_period_equals_that_synced_row(client, db_session):
    """The quote and the sync job can never disagree: quoting 7 or 15 days
    gives exactly the price and data of the row the sync wrote."""
    rows = await _synced_day_pass(db_session)
    for days, row in rows.items():
        for source in rows.values():  # quoting from either variant of the package
            body = (await _quote(client, source.id, days)).json()
            assert Decimal(body["retail_price"]) == Decimal(str(row.retail_price))
            assert Decimal(body["total_data_gb"]) == Decimal(str(row.data_amount_gb))


async def test_quote_follows_the_admin_selling_profit(client, db_session):
    rows = await _synced_day_pass(db_session)
    admin = await register_and_login(client, "daypassprofitadmin")
    # The profit % is one platform-wide setting that also reprices the whole
    # catalog, and this test database has no per-test rollback: put it back
    # exactly as found, or every later pricing test sees 40%.
    previous = await get_selling_profit_pct(db_session)
    had_row = (await db_session.execute(
        select(PlatformSetting).where(PlatformSetting.key == SELLING_PROFIT_KEY)
    )).scalar_one_or_none() is not None
    try:
        await set_selling_profit_pct(db_session, Decimal("40"), admin["user_id"])
        await db_session.commit()
        body = (await _quote(client, rows[7].id, 30)).json()
        assert Decimal(body["retail_price"]) == expected(30, Decimal("40"))[0]
    finally:
        await set_selling_profit_pct(db_session, previous, admin["user_id"])
        if not had_row:
            await db_session.execute(delete(PlatformSetting).where(PlatformSetting.key == SELLING_PROFIT_KEY))
        await db_session.commit()


@pytest.mark.parametrize("days", [0, -1, 366, 1000])
async def test_days_out_of_range_is_400(client, db_session, days):
    rows = await _synced_day_pass(db_session)
    res = await _quote(client, rows[7].id, days)
    assert res.status_code == 400, res.text


async def test_non_integer_days_is_422(client, db_session):
    rows = await _synced_day_pass(db_session)
    assert (await _quote(client, rows[7].id, "ten")).status_code == 422


async def test_a_fixed_data_package_is_400(client, db_session):
    product = await create_test_product(db_session)  # VivaPe-style, no period
    res = await _quote(client, product.id, 10)
    assert res.status_code == 400
    assert "isn't a Day Pass" in res.json()["detail"]


async def test_a_vivape_period_product_is_400(client, db_session):
    """VivaPe's create-transaction takes no period, so its products are only
    ever their own synced period, even if one carried a period number."""
    product = await create_test_product(db_session)
    product.supplier_period_num = 7
    await db_session.commit()
    res = await _quote(client, product.id, 10)
    assert res.status_code == 400
    assert "own" in res.json()["detail"]


async def test_a_day_pass_without_daily_terms_yet_is_400(client, db_session):
    rows = await _synced_day_pass(db_session)
    rows[7].supplier_daily_price_scaled = None
    await db_session.commit()
    res = await _quote(client, rows[7].id, 10)
    assert res.status_code == 400


async def test_unknown_or_inactive_product_is_404(client, db_session):
    rows = await _synced_day_pass(db_session)
    rows[7].is_active = False
    await db_session.commit()
    assert (await _quote(client, rows[7].id, 10)).status_code == 404
    assert (await _quote(client, "no-such-product", 10)).status_code == 404
