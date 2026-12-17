"""FR-M04: public GET /support/faq - active articles only, ?q= and ?tag=,
no auth, ordered by title (FaqArticle has no admin order field).

The test database is shared across the whole suite and other tests create
FAQ articles too (the AI assistant's, the admin CRUD's), so every test here
seeds articles carrying its own unique token and asserts only on those -
never on "the whole list is exactly X".
"""
import uuid

import pytest

from app.models.faq import FaqArticle
from conftest import register_and_login

pytestmark = pytest.mark.asyncio


async def _seed(db_session) -> str:
    u = uuid.uuid4().hex[:8]
    db_session.add_all([
        FaqArticle(title=f"Installing your eSIM {u}", body="Scan the QR code from My eSIMs.",
                   tags=f"install{u}, qr{u}", is_active=True),
        FaqArticle(title=f"Data roaming {u}", body="Turn on data roaming for the eSIM line.",
                   tags=f"data{u}-roaming", is_active=True),
        FaqArticle(title=f"Activation problems {u}", body=f"Restart the phone {u}.",
                   tags=f"Data{u}, activation{u}", is_active=True),
        FaqArticle(title=f"Retired draft {u}", body="Old QR advice.", tags=f"qr{u}", is_active=False),
    ])
    await db_session.commit()
    return u


async def _titles(client, **params):
    res = await client.get("/api/v1/support/faq", params=params)  # no Authorization header
    assert res.status_code == 200, res.text
    return [a["title"] for a in res.json()]


async def test_a_query_matching_nothing_is_an_empty_list(client, db_session):
    assert await _titles(client, q=f"no-such-article-{uuid.uuid4().hex}") == []


async def test_lists_active_articles_only_ordered_by_title_without_auth(client, db_session):
    u = await _seed(db_session)
    res = await client.get("/api/v1/support/faq")
    assert res.status_code == 200
    mine = [a for a in res.json() if a["title"].endswith(u)]
    assert [a["title"] for a in mine] == [f"Activation problems {u}", f"Data roaming {u}", f"Installing your eSIM {u}"]
    assert set(mine[0]) == {"id", "title", "body", "tags"}
    assert mine[2]["tags"] == [f"install{u}", f"qr{u}"]


async def test_q_matches_title_body_or_tag_case_insensitively(client, db_session):
    u = await _seed(db_session)
    assert await _titles(client, q=f"INSTALLING YOUR ESIM {u}".upper()) == [f"Installing your eSIM {u}"]  # title
    assert await _titles(client, q=f"restart the phone {u}") == [f"Activation problems {u}"]             # body
    assert await _titles(client, q=f"activation{u}") == [f"Activation problems {u}"]                     # tag
    assert await _titles(client, q=f"qr{u}") == [f"Installing your eSIM {u}"]  # tag; the inactive one stays hidden


async def test_tag_is_an_exact_tag_match(client, db_session):
    u = await _seed(db_session)
    assert await _titles(client, tag=f"data{u}") == [f"Activation problems {u}"]  # not "data<u>-roaming"
    assert await _titles(client, tag=f"DATA{u}-ROAMING") == [f"Data roaming {u}"]
    assert await _titles(client, tag=f"qr{u}") == [f"Installing your eSIM {u}"]


async def test_admin_faq_crud_still_works_alongside(client, db_session, promote_role):
    admin = await register_and_login(client, "faqpublicadmin")
    await promote_role(admin["user_id"], "ADMIN")
    title = f"Top-ups {uuid.uuid4().hex[:8]}"
    created = await client.post("/api/v1/admin/faq", json={"title": title, "body": "Open My eSIMs."},
                                headers=admin["headers"])
    assert created.status_code == 200, created.text
    assert title in await _titles(client)
