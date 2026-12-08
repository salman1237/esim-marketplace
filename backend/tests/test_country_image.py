"""FR-M01: Country.image_url - null by default, set and cleared by an admin,
present in GET /catalog/countries and GET /catalog/destinations/{slug}."""
import pytest

from app.models.catalog import Country
from conftest import create_test_product, register_and_login

pytestmark = pytest.mark.asyncio

IMG = "https://cdn.example.com/destinations/testland.jpg"


async def _country(db_session):
    product = await create_test_product(db_session)
    return await db_session.get(Country, product.country_id)


async def _admin(client, promote_role, name="countryimgadmin"):
    admin = await register_and_login(client, name)
    await promote_role(admin["user_id"], "ADMIN")
    return admin


async def _public_views(client, country):
    listed = (await client.get("/api/v1/catalog/countries", params={"search": country.name_en})).json()
    from_list = next(c for c in listed if c["id"] == country.id)
    slug = from_list["slug"]
    dest = (await client.get(f"/api/v1/catalog/destinations/{slug}")).json()
    return from_list, dest["country"]


async def test_image_url_is_null_by_default_in_both_endpoints(client, db_session):
    country = await _country(db_session)
    from_list, from_destination = await _public_views(client, country)
    assert from_list["image_url"] is None
    assert from_destination["image_url"] is None


async def test_admin_sets_then_clears_the_image(client, db_session, promote_role):
    country = await _country(db_session)
    admin = await _admin(client, promote_role)

    res = await client.put(f"/api/v1/admin/countries/{country.id}/image", json={"image_url": IMG},
                           headers=admin["headers"])
    assert res.status_code == 200, res.text
    assert res.json()["image_url"] == IMG
    from_list, from_destination = await _public_views(client, country)
    assert from_list["image_url"] == IMG
    assert from_destination["image_url"] == IMG
    admin_list = (await client.get("/api/v1/admin/countries", params={"search": country.name_en},
                                   headers=admin["headers"])).json()["countries"]
    assert next(c for c in admin_list if c["id"] == country.id)["image_url"] == IMG

    for clearing in ({"image_url": None}, {"image_url": ""}, {}):
        await client.put(f"/api/v1/admin/countries/{country.id}/image", json={"image_url": IMG},
                         headers=admin["headers"])
        res = await client.put(f"/api/v1/admin/countries/{country.id}/image", json=clearing,
                               headers=admin["headers"])
        assert res.status_code == 200, res.text
        assert res.json()["image_url"] is None
        from_list, from_destination = await _public_views(client, country)
        assert from_list["image_url"] is None and from_destination["image_url"] is None


async def test_only_https_urls_are_accepted(client, db_session, promote_role):
    country = await _country(db_session)
    admin = await _admin(client, promote_role, "countryimghttps")
    for bad in ("http://cdn.example.com/x.jpg", "not a url", "javascript:alert(1)"):
        res = await client.put(f"/api/v1/admin/countries/{country.id}/image", json={"image_url": bad},
                               headers=admin["headers"])
        assert res.status_code == 422, bad
    from_list, _ = await _public_views(client, country)
    assert from_list["image_url"] is None


async def test_only_admins_can_set_it_and_unknown_country_404s(client, db_session, promote_role):
    country = await _country(db_session)
    user = await register_and_login(client, "countryimguser")
    res = await client.put(f"/api/v1/admin/countries/{country.id}/image", json={"image_url": IMG},
                           headers=user["headers"])
    assert res.status_code == 403

    admin = await _admin(client, promote_role, "countryimg404")
    res = await client.put("/api/v1/admin/countries/987654321/image", json={"image_url": IMG},
                           headers=admin["headers"])
    assert res.status_code == 404
