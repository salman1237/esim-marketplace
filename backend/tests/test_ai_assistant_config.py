"""FR-C517: the support-chat AI assistant's connection, editable from the
admin console (Super Admin only).

What matters here: the saved settings really are the ones the next reply
uses; the master switch really stops replies (and the typing indicator);
the API key is never sent back to a browser or written to the audit log;
and a saved key can only ever go to the endpoint it was saved with.
"""
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.audit import AuditLog
from app.models.settings import PlatformSetting
from app.models.support import SupportTicket
from app.services import ai_config_svc, ai_svc
from conftest import register_and_login

pytestmark = pytest.mark.asyncio

URL = "/api/v1/admin/ai-assistant"
ENDPOINT = "https://triptel-test.openai.azure.com"
# Generated, never literal, so it can't be mistaken for a leaked credential.
KEY = f"sk-test-{uuid.uuid4().hex}"
ENV_KEY = f"env-test-{uuid.uuid4().hex}"


@pytest.fixture(autouse=True)
async def _no_saved_config(monkeypatch):
    """The schema lives for the whole test session, so a row left by one
    test would switch the assistant off for every later AI test."""
    monkeypatch.setattr(settings, "AZURE_OPENAI_API_KEY", ENV_KEY, raising=False)
    monkeypatch.setattr(settings, "AZURE_OPENAI_ENDPOINT", "https://env-test.openai.azure.com", raising=False)
    monkeypatch.setattr(settings, "AZURE_OPENAI_CHAT_DEPLOYMENT", "gpt-5-mini", raising=False)
    # Opening a ticket would start a real background reply; each test calls
    # generate_and_post itself, with the model mocked.
    monkeypatch.setattr(ai_svc, "maybe_auto_reply", lambda *a, **k: None)

    async def _clear():
        async with AsyncSessionLocal() as s:
            await s.execute(delete(PlatformSetting).where(PlatformSetting.key == ai_config_svc.AI_CONFIG_KEY))
            await s.commit()

    await _clear()
    yield
    await _clear()


async def _super_admin(client, promote_role):
    admin = await register_and_login(client, "aiconfsuper")
    await promote_role(admin["user_id"], "SUPER_ADMIN")
    return admin


def _model_answer(text: str = "Hello from the new model"):
    r = MagicMock()
    r.raise_for_status = lambda: None
    payload = {"reply": text, "show_package_refs": [], "show_order_refs": [], "needs_human": False}
    r.json = lambda: {"choices": [{"message": {"content": json.dumps(payload)}}], "usage": {}}
    return r


async def _open_ticket(client, user):
    res = await client.post(
        "/api/v1/support/tickets",
        data={"subject": "Need an eSIM", "body": "Hi", "category": "ESIM"},
        headers=user["headers"],
    )
    assert res.status_code == 200, res.text
    return res.json()


async def _messages(client, user, ticket_id):
    return (await client.get(f"/api/v1/support/tickets/{ticket_id}", headers=user["headers"])).json()["messages"]


# --- who can see and change it ------------------------------------------------

async def test_only_a_super_admin_can_read_or_change_it(client, promote_role):
    assert (await client.get(URL)).status_code == 401
    admin = await register_and_login(client, "aiconfadmin")
    await promote_role(admin["user_id"], "ADMIN")
    assert (await client.get(URL, headers=admin["headers"])).status_code == 403
    assert (await client.put(URL, json={"enabled": False}, headers=admin["headers"])).status_code == 403
    assert (await client.post(f"{URL}/test", headers=admin["headers"])).status_code == 403

    sup = await _super_admin(client, promote_role)
    res = await client.get(URL, headers=sup["headers"])
    assert res.status_code == 200
    body = res.json()
    assert body["source"] == "environment" and body["enabled"] is True and body["active"] is True
    assert body["api_key_last4"] == ENV_KEY[-4:]
    assert ENV_KEY not in res.text, "the server's key was sent to the browser"


# --- saving a custom connection ---------------------------------------------

async def test_a_saved_connection_is_what_the_next_reply_uses(client, promote_role):
    sup = await _super_admin(client, promote_role)
    res = await client.put(URL, json={
        "enabled": True, "use_custom": True, "endpoint": ENDPOINT + "/", "deployment": "gpt-5.1-chat", "api_key": KEY,
    }, headers=sup["headers"])
    assert res.status_code == 200, res.text
    assert KEY not in res.text
    body = res.json()
    assert (body["source"], body["endpoint"], body["deployment"]) == ("admin", ENDPOINT, "gpt-5.1-chat")
    assert body["api_key_last4"] == KEY[-4:]

    customer = await register_and_login(client, "aiconfcust")
    opened = await _open_ticket(client, customer)
    fake = AsyncMock(return_value=_model_answer())
    async with AsyncSessionLocal() as s:
        with patch("httpx.AsyncClient.post", fake):
            await ai_svc.generate_and_post(s, opened["id"])
    assert fake.await_count == 1
    (url,), kwargs = fake.await_args
    assert url == f"{ENDPOINT}/openai/v1/chat/completions"
    assert kwargs["headers"]["Authorization"] == f"Bearer {KEY}"
    assert kwargs["json"]["model"] == "gpt-5.1-chat"
    assert [m["body"] for m in await _messages(client, customer, opened["id"])][-1] == "Hello from the new model"


async def test_the_key_is_stored_encrypted_and_never_audited(client, promote_role):
    sup = await _super_admin(client, promote_role)
    await client.put(URL, json={
        "enabled": True, "use_custom": True, "endpoint": ENDPOINT, "deployment": "gpt-5-mini", "api_key": KEY,
    }, headers=sup["headers"])

    async with AsyncSessionLocal() as s:
        row = await s.get(PlatformSetting, ai_config_svc.AI_CONFIG_KEY)
        assert row.is_public is False, "the AI settings would be served on the public settings endpoint"
        assert KEY not in json.dumps(row.value), "the key is stored in plain text"
        logs = (await s.execute(select(AuditLog).where(AuditLog.action == "UPDATE_AI_ASSISTANT_CONFIG"))).scalars().all()
    assert logs, "the change was not audited"
    assert all(KEY not in json.dumps([l.before_state, l.after_state]) for l in logs)
    assert logs[-1].after_state["api_key_changed"] is True

    public = await client.get("/api/v1/settings/public")
    assert ai_config_svc.AI_CONFIG_KEY not in public.text and KEY not in public.text


async def test_a_blank_key_keeps_the_saved_one_for_the_same_endpoint_only(client, promote_role):
    sup = await _super_admin(client, promote_role)
    base = {"enabled": True, "use_custom": True, "endpoint": ENDPOINT, "deployment": "gpt-5-mini", "api_key": KEY}
    assert (await client.put(URL, json=base, headers=sup["headers"])).status_code == 200

    # Change only the model: the key stays.
    res = await client.put(URL, json={**base, "deployment": "gpt-4.1-mini", "api_key": ""}, headers=sup["headers"])
    assert res.status_code == 200, res.text
    async with AsyncSessionLocal() as s:
        cfg = await ai_config_svc.get_ai_config(s)
    assert (cfg.api_key, cfg.deployment) == (KEY, "gpt-4.1-mini")

    # Point the saved key at another server: refused, nothing changes.
    res = await client.put(URL, json={**base, "endpoint": "https://elsewhere.example.com", "api_key": None},
                           headers=sup["headers"])
    assert res.status_code == 400
    assert "again" in res.json()["detail"]
    res = await client.post(f"{URL}/test", json={**base, "endpoint": "https://elsewhere.example.com", "api_key": ""},
                            headers=sup["headers"])
    assert res.status_code == 400, "the connection test would send the saved key to a new host"
    async with AsyncSessionLocal() as s:
        assert (await ai_config_svc.get_ai_config(s)).endpoint == ENDPOINT


@pytest.mark.parametrize("endpoint", [
    "http://triptel-test.openai.azure.com",
    "https://10.0.0.5",
    "https://[::1]",
    "https://localhost:8000",
    "https://esim-db.internal",
    "https://intranet",
    "https://user:pw@triptel-test.openai.azure.com",
    "https://triptel-test.openai.azure.com/?redirect=x",
    "",
])
async def test_endpoints_the_key_must_not_go_to_are_refused(client, promote_role, endpoint):
    sup = await _super_admin(client, promote_role)
    res = await client.put(URL, json={
        "enabled": True, "use_custom": True, "endpoint": endpoint, "deployment": "gpt-5-mini", "api_key": KEY,
    }, headers=sup["headers"])
    assert res.status_code == 400, res.text


async def test_a_bad_model_name_is_refused(client, promote_role):
    sup = await _super_admin(client, promote_role)
    res = await client.put(URL, json={
        "enabled": True, "use_custom": True, "endpoint": ENDPOINT, "deployment": "gpt 5/../x", "api_key": KEY,
    }, headers=sup["headers"])
    assert res.status_code == 400


# --- the master switch --------------------------------------------------------

async def test_switched_off_there_is_no_reply_and_no_typing(client, promote_role, monkeypatch):
    sup = await _super_admin(client, promote_role)
    res = await client.put(URL, json={"enabled": False}, headers=sup["headers"])
    assert res.status_code == 200, res.text
    assert (res.json()["enabled"], res.json()["active"], res.json()["source"]) == (False, False, "environment")

    typing = []
    monkeypatch.setattr(ai_svc, "_typing", AsyncMock(side_effect=lambda t: typing.append(t)))
    customer = await register_and_login(client, "aiconfoff")
    opened = await _open_ticket(client, customer)
    fake = AsyncMock(return_value=_model_answer("should never be sent"))
    async with AsyncSessionLocal() as s:
        with patch("httpx.AsyncClient.post", fake):
            await ai_svc.generate_and_post(s, opened["id"])
    assert fake.await_count == 0
    assert typing == [], "the customer saw the AI typing while it was switched off"
    assert len(await _messages(client, customer, opened["id"])) == 1


async def test_unconfigured_there_is_no_reply_and_no_typing(client, monkeypatch):
    monkeypatch.setattr(settings, "AZURE_OPENAI_API_KEY", "", raising=False)
    typing = []
    monkeypatch.setattr(ai_svc, "_typing", AsyncMock(side_effect=lambda t: typing.append(t)))
    customer = await register_and_login(client, "aiconfnone")
    opened = await _open_ticket(client, customer)
    fake = AsyncMock(return_value=_model_answer())
    async with AsyncSessionLocal() as s:
        with patch("httpx.AsyncClient.post", fake):
            await ai_svc.generate_and_post(s, opened["id"])
    assert fake.await_count == 0 and typing == []


async def test_reset_goes_back_to_the_server_settings_switched_on(client, promote_role):
    sup = await _super_admin(client, promote_role)
    await client.put(URL, json={
        "enabled": False, "use_custom": True, "endpoint": ENDPOINT, "deployment": "gpt-5-mini", "api_key": KEY,
    }, headers=sup["headers"])
    res = await client.delete(URL, headers=sup["headers"])
    assert res.status_code == 200
    assert (res.json()["source"], res.json()["enabled"], res.json()["active"]) == ("environment", True, True)
    async with AsyncSessionLocal() as s:
        assert await s.get(PlatformSetting, ai_config_svc.AI_CONFIG_KEY) is None
        assert (await s.execute(select(AuditLog).where(AuditLog.action == "RESET_AI_ASSISTANT_CONFIG"))).scalars().first()


async def test_choosing_server_settings_drops_the_saved_key(client, promote_role):
    sup = await _super_admin(client, promote_role)
    await client.put(URL, json={
        "enabled": True, "use_custom": True, "endpoint": ENDPOINT, "deployment": "gpt-5-mini", "api_key": KEY,
    }, headers=sup["headers"])
    res = await client.put(URL, json={"enabled": True, "use_custom": False}, headers=sup["headers"])
    assert res.json()["source"] == "environment"
    async with AsyncSessionLocal() as s:
        row = await s.get(PlatformSetting, ai_config_svc.AI_CONFIG_KEY)
    assert "api_key_encrypted" not in row.value


# --- the connection test --------------------------------------------------------

# The test client is itself an httpx.AsyncClient, so these patch the AI's
# own request function rather than httpx.AsyncClient.post.

def _status_error(code: int):
    req = httpx.Request("POST", f"{ENDPOINT}/openai/v1/chat/completions")
    return httpx.HTTPStatusError("err", request=req, response=httpx.Response(code, request=req))


OK_REPLY = {"choices": [{"message": {"content": "{}"}}]}


async def test_the_connection_test_reports_success_and_failure_without_the_key(client, promote_role):
    sup = await _super_admin(client, promote_role)
    form = {"enabled": True, "use_custom": True, "endpoint": ENDPOINT, "deployment": "gpt-5-mini", "api_key": KEY}

    ok = AsyncMock(return_value=OK_REPLY)
    with patch.object(ai_svc, "_post", ok):
        res = await client.post(f"{URL}/test", json=form, headers=sup["headers"])
    assert res.status_code == 200 and res.json()["ok"] is True, res.text
    (config, payload), _ = ok.await_args
    assert (config.endpoint, config.api_key, payload["model"]) == (ENDPOINT, KEY, "gpt-5-mini")

    for code, word in ((401, "refused"), (404, "Not found"), (400, "rejected")):
        with patch.object(ai_svc, "_post", AsyncMock(side_effect=_status_error(code))):
            res = await client.post(f"{URL}/test", json=form, headers=sup["headers"])
        assert res.json()["ok"] is False and word in res.json()["message"], res.text
        assert KEY not in res.text

    with patch.object(ai_svc, "_post", AsyncMock(side_effect=httpx.ConnectError("nope"))):
        res = await client.post(f"{URL}/test", json=form, headers=sup["headers"])
    assert res.json()["ok"] is False and "reach" in res.json()["message"]

    # Testing never saves anything.
    async with AsyncSessionLocal() as s:
        assert await s.get(PlatformSetting, ai_config_svc.AI_CONFIG_KEY) is None


async def test_the_connection_test_without_a_form_tests_what_is_in_use(client, promote_role):
    sup = await _super_admin(client, promote_role)
    ok = AsyncMock(return_value=OK_REPLY)
    with patch.object(ai_svc, "_post", ok):
        res = await client.post(f"{URL}/test", headers=sup["headers"])
    assert res.json()["ok"] is True, res.text
    (config, _), _ = ok.await_args
    assert (config.endpoint, config.api_key, config.source) == ("https://env-test.openai.azure.com", ENV_KEY, "environment")
