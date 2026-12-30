"""Tests verifying modular split, shared base templates, single cart.js, and statuses."""

from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parent.parent


def test_wsgi_exposes_app_with_split_module_routes():
    import wsgi

    rules = {rule.rule for rule in wsgi.app.url_map.iter_rules()}
    expected_routes = {
        "/",
        "/menu",
        "/cart",
        "/checkout",
        "/place-order",
        "/shop/<subdomain>",
        "/shop/<subdomain>/menu",
        "/shop/<subdomain>/cart",
        "/shop/<subdomain>/checkout",
        "/shop/<subdomain>/place-order",
        "/login",
        "/logout",
        "/dashboard",
        "/orders",
        "/current-orders",
        "/current-orders/data",
        "/products",
        "/webhook",
    }
    assert expected_routes.issubset(rules)

    for module_name in (
        "__init__.py",
        "auth.py",
        "storefront.py",
        "cart.py",
        "checkout.py",
        "staff.py",
        "shared.py",
        "statuses.py",
    ):
        assert (ROOT_DIR / "buddy" / module_name).is_file()


def test_shared_base_template_and_single_cart_script(app, client, shop_ids, set_cart):
    shop_id, product_id = shop_ids
    for template_name in (
        "customer_base.html",
        "staff_base.html",
        "login.html",
        "rate_limited.html",
        "error.html",
    ):
        source, _, _ = app.jinja_env.loader.get_source(app.jinja_env, template_name)
        assert '{% extends "base.html" %}' in source

    menu_res = client.get("/shop/alpha/menu")
    assert menu_res.status_code == 200
    assert b"/static/cart.js" in menu_res.data

    set_cart(shop_id, product_id)
    cart_res = client.get("/shop/alpha/cart")
    assert cart_res.status_code == 200
    assert b"/static/cart.js" in cart_res.data

    cart_js = (ROOT_DIR / "static" / "cart.js").read_text(encoding="utf-8")
    assert "/cart-bootstrap" in cart_js
    assert "buddy-cart-bootstrap" in cart_js

    for tmpl in ("menu.html", "cart.html"):
        source, _, _ = app.jinja_env.loader.get_source(app.jinja_env, tmpl)
        assert "navigator.locks" not in source


def test_single_canonical_order_status_definition():
    import database
    import web_app
    from buddy import statuses

    assert database.COUNTABLE_SALES_STATUSES is statuses.COUNTABLE_SALES_STATUSES
    assert database.TERMINAL_ORDER_STATUSES is statuses.TERMINAL_ORDER_STATUSES
    assert web_app.ORDER_STATUSES is statuses.ORDER_STATUSES
    assert web_app.ALLOWED_STATUS_TRANSITIONS is statuses.ALLOWED_STATUS_TRANSITIONS
