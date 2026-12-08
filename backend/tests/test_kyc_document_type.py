"""FR-M03: KYC document_type. Optional on submit (default NID, so older app
builds keep working), returned by /kyc/me and the admin review queue, and
an unknown value is a 422."""
import pytest

from app.models.kyc import KYCDocumentType
from conftest import register_and_login

pytestmark = pytest.mark.asyncio

_TINY_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"


async def _submit(client, user, **fields):
    return await client.post(
        "/api/v1/kyc/submit",
        data={"nid_number": "A1234567", **fields},
        files={"document_front": ("front.png", _TINY_PNG, "image/png")},
        headers=user["headers"],
    )


async def test_omitting_document_type_defaults_to_nid(client, db_session):
    user = await register_and_login(client, "kycdoctypedefault")
    res = await _submit(client, user)
    assert res.status_code == 200, res.text
    me = (await client.get("/api/v1/kyc/me", headers=user["headers"])).json()
    assert me["document_type"] == "NID"


@pytest.mark.parametrize("doc_type", [t.value for t in KYCDocumentType])
async def test_each_document_type_round_trips(client, db_session, doc_type):
    user = await register_and_login(client, f"kycdoctype{doc_type.lower().replace('_', '')}")
    res = await _submit(client, user, document_type=doc_type)
    assert res.status_code == 200, res.text
    me = (await client.get("/api/v1/kyc/me", headers=user["headers"])).json()
    assert me["document_type"] == doc_type


async def test_unknown_document_type_is_422(client, db_session):
    user = await register_and_login(client, "kycdoctypebad")
    res = await _submit(client, user, document_type="LIBRARY_CARD")
    assert res.status_code == 422
    me = (await client.get("/api/v1/kyc/me", headers=user["headers"])).json()
    assert me["submitted"] is False


async def test_resubmitting_changes_the_document_type(client, db_session):
    user = await register_and_login(client, "kycdoctyperesubmit")
    await _submit(client, user, document_type="NID")
    await _submit(client, user, document_type="PASSPORT")
    me = (await client.get("/api/v1/kyc/me", headers=user["headers"])).json()
    assert me["document_type"] == "PASSPORT"


async def test_admin_review_queue_shows_the_document_type(client, db_session, promote_role):
    user = await register_and_login(client, "kycdoctypequeued")
    await _submit(client, user, document_type="DRIVING_LICENSE")
    admin = await register_and_login(client, "kycdoctypeadmin")
    await promote_role(admin["user_id"], "ADMIN")

    queue = (await client.get("/api/v1/admin/kyc/queue", headers=admin["headers"])).json()
    mine = next(k for k in queue if k["user_id"] == user["user_id"])
    assert mine["document_type"] == "DRIVING_LICENSE"
    assert mine["nid_number"] == "A1234567"
