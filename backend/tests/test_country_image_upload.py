"""FR-M01 follow-up: an admin uploads a destination photo, and it is always
compressed first (image_svc): upright from EXIF, metadata stripped, at most
1600px, WebP. The stored image_url is a full https URL, the same shape a
pasted URL has."""
import io

import pytest
from PIL import Image

from app.api.v1 import admin as admin_api
from app.models.catalog import Country
from app.services import image_svc
from conftest import create_test_product, register_and_login

pytestmark = pytest.mark.asyncio


@pytest.fixture
def upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(admin_api, "DESTINATION_IMAGE_DIR", tmp_path)
    return tmp_path


def _photo(fmt="JPEG", size=(3000, 2000), mode="RGB", orientation=None, gps=False) -> bytes:
    img = Image.new(mode, size, (200, 30, 30, 128) if mode == "RGBA" else (200, 30, 30))
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    if gps:
        exif[0x010F] = "PhoneMaker"  # Make
        exif[0x8825] = {2: (23.0, 48.0, 0.0)}  # GPSInfo: latitude
    out = io.BytesIO()
    kwargs = {"exif": exif.tobytes()} if (orientation or gps) else {}
    img.save(out, format=fmt, **kwargs)
    return out.getvalue()


async def _setup(client, db_session, promote_role, name="countryupload"):
    product = await create_test_product(db_session)
    country = await db_session.get(Country, product.country_id)
    admin = await register_and_login(client, name)
    await promote_role(admin["user_id"], "ADMIN")
    return country, admin


async def _upload(client, country_id, headers, data, filename="photo.jpg", ctype="image/jpeg"):
    return await client.post(f"/api/v1/admin/countries/{country_id}/image/upload",
                             files={"file": (filename, data, ctype)}, headers=headers)


async def test_upload_compresses_and_sets_a_full_https_url(client, db_session, promote_role, upload_dir):
    country, admin = await _setup(client, db_session, promote_role)
    raw = _photo(size=(4000, 3000))
    res = await _upload(client, country.id, admin["headers"], raw)
    assert res.status_code == 200, res.text
    body = res.json()

    assert body["image_url"].startswith("https://") and "/api/v1/uploads/destinations/" in body["image_url"]
    assert body["image_url"].endswith(".webp")
    assert (body["width"], body["height"]) == (1600, 1200)
    stored = upload_dir / body["image_url"].rsplit("/", 1)[1]
    assert stored.exists()
    assert body["stored_bytes"] == stored.stat().st_size < len(raw) == body["original_bytes"]
    with Image.open(stored) as im:
        assert im.format == "WEBP" and im.size == (1600, 1200)

    listed = (await client.get("/api/v1/catalog/countries", params={"search": country.name_en})).json()
    assert next(c for c in listed if c["id"] == country.id)["image_url"] == body["image_url"]


async def test_a_small_photo_is_never_enlarged(client, db_session, promote_role, upload_dir):
    country, admin = await _setup(client, db_session, promote_role, "uploadsmall")
    res = await _upload(client, country.id, admin["headers"], _photo(fmt="PNG", size=(640, 400)),
                        "p.png", "image/png")
    assert res.status_code == 200, res.text
    assert (res.json()["width"], res.json()["height"]) == (640, 400)


async def test_exif_orientation_is_applied_and_metadata_stripped(client, db_session, promote_role, upload_dir):
    """Orientation 6 = the camera was turned: a 3000x2000 sensor image is
    really a 2000x3000 portrait photo. GPS must never be published."""
    country, admin = await _setup(client, db_session, promote_role, "uploadexif")
    res = await _upload(client, country.id, admin["headers"], _photo(orientation=6, gps=True))
    assert res.status_code == 200, res.text
    stored = upload_dir / res.json()["image_url"].rsplit("/", 1)[1]
    with Image.open(stored) as im:
        assert im.size == (1067, 1600)
        assert not im.getexif()
        assert "exif" not in im.info


async def test_transparency_is_kept(client, db_session, promote_role, upload_dir):
    country, admin = await _setup(client, db_session, promote_role, "uploadalpha")
    res = await _upload(client, country.id, admin["headers"], _photo(fmt="PNG", size=(800, 800), mode="RGBA"),
                        "a.png", "image/png")
    stored = upload_dir / res.json()["image_url"].rsplit("/", 1)[1]
    with Image.open(stored) as im:
        assert im.mode == "RGBA"


@pytest.mark.parametrize("data,filename,ctype", [
    (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "x.svg", "image/svg+xml"),
    (b"not an image at all", "x.jpg", "image/jpeg"),  # lies about its type
    (b"", "empty.jpg", "image/jpeg"),
])
async def test_non_images_are_rejected_and_nothing_is_stored(client, db_session, promote_role, upload_dir,
                                                            data, filename, ctype):
    country, admin = await _setup(client, db_session, promote_role, "uploadbad")
    res = await _upload(client, country.id, admin["headers"], data, filename, ctype)
    assert res.status_code == 400, res.text
    assert list(upload_dir.iterdir()) == []
    await db_session.refresh(country)
    assert country.image_url is None


async def test_a_gif_is_rejected(client, db_session, promote_role, upload_dir):
    country, admin = await _setup(client, db_session, promote_role, "uploadgif")
    res = await _upload(client, country.id, admin["headers"], _photo(fmt="GIF", size=(50, 50)), "a.gif", "image/gif")
    assert res.status_code == 400
    assert "JPEG, PNG or WebP" in res.json()["detail"]


async def test_too_large_a_file_is_rejected(client, db_session, promote_role, upload_dir):
    country, admin = await _setup(client, db_session, promote_role, "uploadbig")
    res = await _upload(client, country.id, admin["headers"], b"\xff" * (image_svc.MAX_INPUT_BYTES + 1))
    assert res.status_code == 400
    assert "too large" in res.json()["detail"]


async def test_too_many_pixels_is_refused_before_decoding(monkeypatch):
    monkeypatch.setattr(image_svc, "MAX_PIXELS", 1000)
    with pytest.raises(image_svc.ImageRejected, match="too large to process"):
        image_svc.compress_photo(_photo(size=(100, 100)))


async def test_only_admins_can_upload(client, db_session, promote_role, upload_dir):
    country, _ = await _setup(client, db_session, promote_role, "uploadadmin")
    customer = await register_and_login(client, "uploadcustomer")
    assert (await _upload(client, country.id, customer["headers"], _photo())).status_code == 403
    assert (await _upload(client, country.id, {}, _photo())).status_code == 401
    assert list(upload_dir.iterdir()) == []


async def test_unknown_country_is_404(client, db_session, promote_role, upload_dir):
    _, admin = await _setup(client, db_session, promote_role, "upload404")
    assert (await _upload(client, 987654321, admin["headers"], _photo())).status_code == 404
