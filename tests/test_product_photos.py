"""Tests for product photo uploads, image verification, placeholders, and storage."""

import io
from pathlib import Path
import re

from PIL import Image
from sqlalchemy.exc import SQLAlchemyError

from database import Product, db


ROOT_DIR = Path(__file__).resolve().parent.parent


def _make_image_bytes(fmt, size=(40, 30), color=(200, 40, 40)):
    buf = io.BytesIO()
    img = Image.new("RGB", size, color)
    img.save(buf, format=fmt)
    return buf.getvalue()


def _login_owner(client):
    assert client.get("/login").status_code == 200
    with client.session_transaction() as sess:
        csrf = sess["csrf_token"]
    assert client.post(
        "/login",
        data={
            "email": "owner@alpha.test",
            "password": "correct-test-password",
            "csrf_token": csrf,
        },
    ).status_code == 302
    assert client.get("/products").status_code == 200
    with client.session_transaction() as sess:
        return sess["csrf_token"]


def test_menu_and_home_show_placeholder_when_product_has_no_photo(client):
    home = client.get("/shop/alpha")
    menu = client.get("/shop/alpha/menu")
    assert home.status_code == 200
    assert menu.status_code == 200
    assert b"product-card" not in home.data
    assert b'href="/shop/alpha/menu?category=Chicken"' in home.data
    assert b'href="/shop/alpha/menu?category=Mutton"' in home.data
    assert b"/static/product-placeholder.svg" in menu.data

    placeholder = client.get("/static/product-placeholder.svg")
    assert placeholder.status_code == 200
    assert b"<svg" in placeholder.data


def test_owner_can_upload_jpg_png_webp_with_server_filename_and_persistent_storage(
    app, client, shop_ids
):
    _, default_product_id = shop_ids
    csrf_token = _login_owner(client)

    # 1. Create product with PNG photo using dangerous client filename
    png_bytes = _make_image_bytes("PNG")
    create_res = client.post(
        "/products/new",
        content_type="multipart/form-data",
        data={
            "csrf_token": csrf_token,
            "name": "Mutton Boneless",
            "category": "Mutton",
            "price": "720.00",
            "active": "1",
            "photo": (io.BytesIO(png_bytes), "../../malicious.html"),
        },
    )
    assert create_res.status_code == 302

    with app.app_context():
        mutton = Product.query.filter_by(name="Mutton Boneless").one()
        png_filename = mutton.image
        assert png_filename is not None
        assert re.fullmatch(r"[0-9a-f]{32}\.png", png_filename)
        assert "malicious" not in png_filename

    stored_png = Path(app.config["UPLOAD_FOLDER"]) / "products" / png_filename
    assert stored_png.is_file()

    # Served safely with nosniff header and appears on storefront + owner products page
    served = client.get(f"/media/product-photos/{png_filename}")
    assert served.status_code == 200
    assert served.mimetype == "image/png"
    assert served.headers.get("X-Content-Type-Options") == "nosniff"
    assert f"/media/product-photos/{png_filename}".encode("utf-8") in client.get("/shop/alpha/menu").data
    assert f"/media/product-photos/{png_filename}".encode("utf-8") in client.get("/products").data

    # 2. Replace with WebP on edit -> deletes old PNG and stores new server-named WebP
    webp_bytes = _make_image_bytes("WEBP")
    edit_res = client.post(
        f"/products/{default_product_id}/edit",
        content_type="multipart/form-data",
        data={
            "csrf_token": csrf_token,
            "name": "Test Chicken",
            "price": "240.00",
            "active": "1",
            "photo": (io.BytesIO(webp_bytes), "photo.png"),  # mismatched ext ignored
        },
    )
    assert edit_res.status_code == 302

    with app.app_context():
        chicken = db.session.get(Product, default_product_id)
        webp_filename = chicken.image
        assert re.fullmatch(r"[0-9a-f]{32}\.webp", webp_filename)

    # Replace chicken's WebP with JPEG and verify old WebP deleted
    jpg_bytes = _make_image_bytes("JPEG")
    replace_res = client.post(
        f"/products/{default_product_id}/edit",
        content_type="multipart/form-data",
        data={
            "csrf_token": csrf_token,
            "name": "Test Chicken",
            "price": "240.00",
            "active": "1",
            "photo": (io.BytesIO(jpg_bytes), "cut.jpeg"),
        },
    )
    assert replace_res.status_code == 302
    with app.app_context():
        chicken = db.session.get(Product, default_product_id)
        jpg_filename = chicken.image
        assert re.fullmatch(r"[0-9a-f]{32}\.jpg", jpg_filename)
    assert not (Path(app.config["UPLOAD_FOLDER"]) / "products" / webp_filename).exists()
    assert (Path(app.config["UPLOAD_FOLDER"]) / "products" / jpg_filename).is_file()

    # Owner can remove photo and restore placeholder cleanly
    remove_res = client.post(
        f"/products/{default_product_id}/edit",
        content_type="multipart/form-data",
        data={
            "csrf_token": csrf_token,
            "name": "Test Chicken",
            "price": "240.00",
            "active": "1",
            "remove_photo": "1",
        },
    )
    assert remove_res.status_code == 302
    with app.app_context():
        assert db.session.get(Product, default_product_id).image is None
    assert not (Path(app.config["UPLOAD_FOLDER"]) / "products" / jpg_filename).exists()
    assert b"/static/product-placeholder.svg" in client.get("/shop/alpha/menu").data


def test_rejects_oversized_fake_corrupt_and_disallowed_image_uploads(
    app, client, shop_ids
):
    _, product_id = shop_ids
    csrf_token = _login_owner(client)

    # 1. Fake image (HTML script disguised with .jpg extension & MIME)
    fake_jpg = client.post(
        "/products/new",
        content_type="multipart/form-data",
        data={
            "csrf_token": csrf_token,
            "name": "Bad Photo Cut",
            "category": "Chicken",
            "price": "300.00",
            "active": "1",
            "photo": (io.BytesIO(b"<html><script>alert(1)</script></html>"), "cut.jpg", "image/jpeg"),
        },
    )
    assert fake_jpg.status_code == 400
    assert b"Bad Photo Cut" in fake_jpg.data  # preserves typed fields

    # 2. Truncated/corrupt JPEG header followed by garbage
    corrupt_jpg = client.post(
        "/products/new",
        content_type="multipart/form-data",
        data={
            "csrf_token": csrf_token,
            "name": "Corrupt Cut",
            "category": "Chicken",
            "price": "300.00",
            "active": "1",
            "photo": (io.BytesIO(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00not-real-jpeg"), "cut.jpg"),
        },
    )
    assert corrupt_jpg.status_code == 400

    # 3. Disallowed image format (valid BMP or GIF is not JPG/PNG/WebP)
    gif_bytes = _make_image_bytes("GIF")
    gif_res = client.post(
        f"/products/{product_id}/edit",
        content_type="multipart/form-data",
        data={
            "csrf_token": csrf_token,
            "name": "Test Chicken",
            "price": "240.00",
            "active": "1",
            "photo": (io.BytesIO(gif_bytes), "anim.gif"),
        },
    )
    assert gif_res.status_code == 400
    assert b"JPG, PNG, or WebP" in gif_res.data

    # 4. File larger than 2 MB rejected cleanly
    oversized = b"\x89PNG\r\n\x1a\n" + (b"0" * (2 * 1024 * 1024 + 10))
    too_big = client.post(
        "/products/new",
        content_type="multipart/form-data",
        data={
            "csrf_token": csrf_token,
            "name": "Huge File Cut",
            "category": "Chicken",
            "price": "300.00",
            "active": "1",
            "photo": (io.BytesIO(oversized), "huge.png"),
        },
    )
    assert too_big.status_code == 400
    assert b"2 MB" in too_big.data

    with app.app_context():
        assert Product.query.filter_by(name="Bad Photo Cut").count() == 0
        assert db.session.get(Product, product_id).image is None


def test_upload_dir_is_gitignored_traversal_blocked_and_orphan_file_cleaned_on_db_error(
    app, client, monkeypatch
):
    gitignore = (ROOT_DIR / ".gitignore").read_text(encoding="utf-8")
    assert "uploads/" in gitignore

    assert client.get("/media/product-photos/..%2Fweb_app.py").status_code == 404
    assert client.get("/media/product-photos/not-a-valid-hex-name.jpg").status_code == 404

    csrf_token = _login_owner(client)
    png_bytes = _make_image_bytes("PNG")

    def fail_add(_obj):
        raise SQLAlchemyError("simulated product insert error")

    monkeypatch.setattr(db.session, "add", fail_add)

    res = client.post(
        "/products/new",
        content_type="multipart/form-data",
        data={
            "csrf_token": csrf_token,
            "name": "Rollback Photo Cut",
            "category": "Chicken",
            "price": "280.00",
            "active": "1",
            "photo": (io.BytesIO(png_bytes), "roll.png"),
        },
    )
    assert res.status_code == 500
    upload_dir = Path(app.config["UPLOAD_FOLDER"]) / "products"
    assert not list(upload_dir.glob("*")) if upload_dir.exists() else True
