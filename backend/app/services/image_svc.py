"""Compress an uploaded photo before it is stored or served.

Used for destination photos (FR-M01): the app downloads them on mobile
data, often abroad, so a 6 MB phone photo must not reach it as-is.

Every upload goes through the same steps, whatever the client:
1. Decode it with Pillow and check the real format from the file's bytes,
   not from the Content-Type header, which the client controls.
2. Refuse anything too large to decode safely (decompression bombs).
3. Turn it upright from its EXIF orientation, then drop all metadata
   (EXIF/GPS: a phone photo can carry where it was taken).
4. Shrink it to at most MAX_EDGE px on the longest side (never enlarge).
5. Re-encode it as WebP. Every current browser and Flutter's Image widget
   read WebP, and it is much smaller than JPEG at the same quality.
"""
import io
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_INPUT_BYTES = 10 * 1024 * 1024  # a full-size phone photo fits
MAX_PIXELS = 50_000_000             # ~8000x6000; bigger is refused, not decoded
MAX_EDGE = 1600                     # sharp on a phone header and a desktop card
WEBP_QUALITY = 80
ACCEPTED_FORMATS = {"JPEG", "PNG", "WEBP"}


class ImageRejected(ValueError):
    """Not a usable photo; the message is safe to show the admin."""


@dataclass(frozen=True)
class CompressedImage:
    data: bytes
    width: int
    height: int
    original_bytes: int


def compress_photo(raw: bytes, *, max_edge: int = MAX_EDGE, quality: int = WEBP_QUALITY) -> CompressedImage:
    if not raw:
        raise ImageRejected("The file is empty.")
    if len(raw) > MAX_INPUT_BYTES:
        raise ImageRejected(f"The file is too large (max {MAX_INPUT_BYTES // (1024 * 1024)} MB).")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.format not in ACCEPTED_FORMATS:
                raise ImageRejected("Upload a JPEG, PNG or WebP photo.")
            # Read from the header, before decoding a single pixel.
            if im.width * im.height > MAX_PIXELS:
                raise ImageRejected("The image is too large to process. Use a smaller photo.")
            im.seek(0)  # an animated WebP/PNG keeps only its first frame
            im.load()
            img = ImageOps.exif_transpose(im)
    except ImageRejected:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        raise ImageRejected("That file isn't a readable image.")

    has_alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
    img = img.convert("RGBA" if has_alpha else "RGB")
    img.thumbnail((max_edge, max_edge), Image.LANCZOS)

    out = io.BytesIO()
    # No exif/icc_profile arguments: the output carries no metadata.
    img.save(out, format="WEBP", quality=quality, method=6)
    return CompressedImage(data=out.getvalue(), width=img.width, height=img.height, original_bytes=len(raw))
