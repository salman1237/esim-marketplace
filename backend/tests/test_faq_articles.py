"""FR-C501: staff-authored FAQ articles the AI assistant's keyword
lookup searches (kb_svc.find_faq) - admin CRUD only, no embedding step.
"""
import pytest

from conftest import register_and_login

pytestmark = pytest.mark.asyncio


async def _staff(client, promote_role, name="faqadmin", role="ADMIN"):
    admin = await register_and_login(client, name)
    await promote_role(admin["user_id"], role)
    return admin


async def test_non_admin_cannot_manage_faq_articles(client, db_session):
    user = await register_and_login(client, "faqplainuser")
    res = await client.post(
        "/api/v1/admin/faq",
        json={"title": "Should be rejected", "body": "..."},
        headers=user["headers"],
    )
    assert res.status_code == 403


async def test_admin_creates_lists_updates_and_deletes_an_article(client, db_session, promote_role):
    admin = await _staff(client, promote_role)

    created = await client.post(
        "/api/v1/admin/faq",
        json={"title": "eSIM not activating", "body": "Toggle airplane mode.", "tags": "activation"},
        headers=admin["headers"],
    )
    assert created.status_code == 200, created.text
    article = created.json()
    assert article["title"] == "eSIM not activating"
    assert article["is_active"] is True

    listed = await client.get("/api/v1/admin/faq", headers=admin["headers"])
    assert listed.status_code == 200, listed.text
    assert any(a["id"] == article["id"] for a in listed.json())

    updated = await client.put(
        f"/api/v1/admin/faq/{article['id']}",
        json={"title": "eSIM not activating (updated)", "body": "Toggle airplane mode twice.", "tags": "activation", "is_active": False},
        headers=admin["headers"],
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["title"] == "eSIM not activating (updated)"
    assert updated.json()["is_active"] is False

    deleted = await client.delete(f"/api/v1/admin/faq/{article['id']}", headers=admin["headers"])
    assert deleted.status_code == 200, deleted.text
    listed_after = await client.get("/api/v1/admin/faq", headers=admin["headers"])
    assert not any(a["id"] == article["id"] for a in listed_after.json())


async def test_updating_a_missing_article_404s(client, db_session, promote_role):
    admin = await _staff(client, promote_role, "faqadmin404")
    res = await client.put(
        "/api/v1/admin/faq/not-a-real-id",
        json={"title": "A real title", "body": "y"},
        headers=admin["headers"],
    )
    assert res.status_code == 404, res.text
