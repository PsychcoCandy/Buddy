"""Tests for mobile viewport tags and 360px responsive layout rules."""

from pathlib import Path
import re


VIEWPORT_META = b'<meta name="viewport" content="width=device-width, initial-scale=1">'


def login_staff(app):
    staff = app.test_client()
    login_page = staff.get("/login")
    assert login_page.status_code == 200
    with staff.session_transaction() as session:
        token = session["csrf_token"]
    res = staff.post(
        "/login",
        data={
            "email": "owner@alpha.test",
            "password": "correct-test-password",
            "csrf_token": token,
        },
    )
    assert res.status_code == 302
    assert staff.get("/search-order").status_code == 200
    with staff.session_transaction() as session:
        return staff, session["csrf_token"]


def test_every_template_and_rendered_page_has_mobile_viewport(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    templates_dir = Path(app.root_path) / "templates"
    for template_path in sorted(templates_dir.glob("*.html")):
        source, _, _ = app.jinja_env.loader.get_source(app.jinja_env, template_path.name)
        rendered_with_viewport = (
            '<meta name="viewport" content="width=device-width, initial-scale=1">' in source
            or '{% extends "base.html" %}' in source
            or '{% extends "customer_base.html" %}' in source
            or '{% extends "staff_base.html" %}' in source
        )
        assert rendered_with_viewport, f"Missing viewport meta in {template_path.name}"

    base_source, _, _ = app.jinja_env.loader.get_source(app.jinja_env, "base.html")
    assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in base_source

    # Verify rendered responses for public and staff routes
    assert VIEWPORT_META in client.get("/shop/alpha").data
    assert VIEWPORT_META in client.get("/shop/alpha/menu").data
    set_cart(shop_id, product_id)
    assert VIEWPORT_META in client.get("/shop/alpha/cart").data
    checkout_res = client.get("/shop/alpha/checkout")
    assert VIEWPORT_META in checkout_res.data
    key = re.search(br'name="checkout_key"\s+value="([^"]+)"', checkout_res.data).group(1).decode()
    confirm_res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Mobile Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert confirm_res.status_code == 200
    assert VIEWPORT_META in confirm_res.data

    staff, staff_csrf = login_staff(app)
    for path in (
        "/login", "/dashboard", "/orders", "/current-orders", "/phone-order",
        "/search-order", "/order/1", "/products", "/products/new",
        f"/products/{product_id}/edit",
    ):
        res = staff.get(path)
        assert res.status_code == 200
        assert VIEWPORT_META in res.data

    search_res = staff.post(
        "/search-customer",
        data={"name": "Mobile Customer", "csrf_token": staff_csrf},
    )
    assert search_res.status_code == 200
    assert VIEWPORT_META in search_res.data


def test_stylesheet_prevents_360px_horizontal_overflow(app):
    css_path = Path(app.root_path) / "static" / "style.css"
    css = css_path.read_text(encoding="utf-8")

    assert "box-sizing: border-box" in css
    assert "minmax(360px" not in css
    assert "flex-wrap: wrap" in css
    assert "@media (max-width: 600px)" in css
    assert "overflow-wrap: anywhere" in css
