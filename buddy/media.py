"""Product photo validation, server-side naming, and persistent storage helpers."""

import io
from pathlib import Path
import re
import secrets

from PIL import Image, ImageOps, UnidentifiedImageError


MAX_PRODUCT_PHOTO_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_IMAGE_DIMENSION = 10_000
MAX_IMAGE_PIXELS = 25_000_000

FORMAT_TO_EXTENSION = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
}

EXTENSION_TO_MIME = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

SERVER_PHOTO_FILENAME_RE = re.compile(r"^[0-9a-f]{32}\.(jpg|png|webp)$")


class PhotoValidationError(ValueError):
    """Raised when an uploaded product photo violates format, size, or image checks."""


def products_upload_dir(upload_root):
    """Return the resolved directory storing uploaded product photos."""
    return Path(upload_root) / "products"


def is_valid_server_photo_filename(filename):
    return isinstance(filename, str) and bool(SERVER_PHOTO_FILENAME_RE.fullmatch(filename))


def validate_and_prepare_product_photo(file_storage):
    """Validate an uploaded FileStorage as JPG, PNG, or WebP <= 2 MB.

    Returns ``(clean_bytes, server_filename)`` or ``(None, None)`` when no file
    was uploaded. Never trusts client extensions or Content-Type headers.
    """
    if file_storage is None:
        return None, None

    raw_filename = (getattr(file_storage, "filename", None) or "").strip()
    stream = file_storage.stream
    try:
        stream.seek(0)
    except Exception:
        pass
    raw_bytes = stream.read(MAX_PRODUCT_PHOTO_BYTES + 1)

    if not raw_bytes:
        if raw_filename:
            raise PhotoValidationError("Uploaded product photo is empty.")
        return None, None

    if len(raw_bytes) > MAX_PRODUCT_PHOTO_BYTES:
        raise PhotoValidationError("Product photo must be 2 MB or smaller.")

    previous_max_pixels = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as verify_img:
                fmt = (verify_img.format or "").upper()
                if fmt not in FORMAT_TO_EXTENSION:
                    raise PhotoValidationError(
                        "Product photo must be a JPG, PNG, or WebP image."
                    )
                verify_img.verify()
        except PhotoValidationError:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
            raise PhotoValidationError(
                "Uploaded file is not a valid JPG, PNG, or WebP image."
            ) from None

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                fmt = (img.format or "").upper()
                if fmt not in FORMAT_TO_EXTENSION:
                    raise PhotoValidationError(
                        "Product photo must be a JPG, PNG, or WebP image."
                    )
                width, height = img.size
                if (
                    width <= 0
                    or height <= 0
                    or width > MAX_IMAGE_DIMENSION
                    or height > MAX_IMAGE_DIMENSION
                ):
                    raise PhotoValidationError("Product photo dimensions are invalid.")
                img.load()
                transposed = ImageOps.exif_transpose(img)
                if fmt == "JPEG" and transposed.mode not in {"RGB", "L"}:
                    transposed = transposed.convert("RGB")
                out = io.BytesIO()
                save_kwargs = {"format": fmt}
                if fmt in {"JPEG", "WEBP"}:
                    save_kwargs["quality"] = 90
                transposed.save(out, **save_kwargs)
                clean_bytes = out.getvalue()
        except PhotoValidationError:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
            raise PhotoValidationError(
                "Uploaded file could not be decoded as a valid image."
            ) from None
    finally:
        Image.MAX_IMAGE_PIXELS = previous_max_pixels

    if not clean_bytes or len(clean_bytes) > MAX_PRODUCT_PHOTO_BYTES:
        raise PhotoValidationError("Processed product photo exceeds 2 MB limit.")

    ext = FORMAT_TO_EXTENSION[fmt]
    server_filename = f"{secrets.token_hex(16)}{ext}"
    return clean_bytes, server_filename


def save_product_photo_bytes(upload_root, server_filename, data):
    """Write validated image bytes atomically inside the products upload directory."""
    if not is_valid_server_photo_filename(server_filename):
        raise ValueError("Invalid generated photo filename.")
    target_dir = products_upload_dir(upload_root)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / server_filename
    tmp_path = target_dir / f".{server_filename}.{secrets.token_hex(6)}.tmp"
    tmp_path.write_bytes(data)
    tmp_path.replace(target_path)
    return target_path


def delete_product_photo(upload_root, filename):
    """Delete an obsolete server-generated product photo safely."""
    if not is_valid_server_photo_filename(filename):
        return
    base_dir = products_upload_dir(upload_root).resolve()
    target = (base_dir / filename).resolve()
    if target.parent != base_dir:
        return
    target.unlink(missing_ok=True)
