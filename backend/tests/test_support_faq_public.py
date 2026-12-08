"""FR-M04: public GET /support/faq - active articles only, ?q= and ?tag=,
no auth, ordered by title (FaqArticle has no admin order field)."""
import pytest

from app.models.faq import FaqArticle
from conftest import register_and_login

pytestmark = pytest.mark.asyncio


async def _seed(db_session):
    db_session.add_all([
        FaqArticle(title="Installing your eSIM", body="Scan the QR code from My eSIMs.", tags="install, qr", is_active=True),
        FaqArticle(title="Data roaming", body="Turn on data roaming for the eSIM line.", tags="data-roaming", is_active=True),
        FaqArticle(title="Activation problems", body="Restart the phone.", tags="Data, activation", is_active=True),
        FaqArticle(title="Retired draft", body="Old QR advice.", tags="qr", is_active=False),
    ])
    await db_session.commit()


async def test_empty_faq_is_an_empty_list(client, db_session):
    res = await client.get("/api/v1/support/faq")
    assert res.status_code == 200
    assert res.json() == []


async def test_lists_active_articles_only_ordered_by_title_without_auth(client, db_session):
    await _seed(db_session)
    res = await client.get("/api/v1/support/faq")  # no Authorization header
    assert res.status_code == 200
    body = res.json()
    assert [a["title"] for a in body] == ["Activation problems", "Data roaming", "Installing your eSIM"]
    assert set(body[0]) == {"id", "title", "body", "tags"}
    assert body[2]["tags"] == ["install", "qr"]


async def test_q_matches_title_body_or_tag_case_insensitively(client, db_session):
    await _seed(db_session)

    async def titles(q):
        return [a["title"] for a in (await client.get("/api/v1/support/faq", params={"q": q})).json()]

    assert await titles("INSTALLING") == ["Installing your eSIM"]          # title
    assert await titles("restart") == ["Activation problems"]              # body
    assert await titles("activation") == ["Activation problems"]           # title + tag
    assert await titles("qr") == ["Installing your eSIM"]                  # tag; the inactive one stays hidden
    assert await titles("nothing-matches") == []


async def test_tag_is_an_exact_tag_match(client, db_session):
    await _seed(db_session)

    async def titles(tag):
        return [a["title"] for a in (await client.get("/api/v1/support/faq", params={"tag": tag})).json()]

    assert await titles("data") == ["Activation problems"]  # not "data-roaming"
    assert await titles("DATA-ROAMING") == ["Data roaming"]
    assert await titles("qr") == ["Installing your eSIM"]


async def test_admin_faq_crud_still_works_alongside(client, db_session, promote_role):
    admin = await register_and_login(client, "faqpublicadmin")
    await promote_role(admin["user_id"], "ADMIN")
    created = await client.post("/api/v1/admin/faq", json={"title": "Top-ups", "body": "Open My eSIMs."},
                                headers=admin["headers"])
    assert created.status_code == 200, created.text
    assert [a["title"] for a in (await client.get("/api/v1/support/faq")).json()] == ["Top-ups"]
