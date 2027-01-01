"""Tests for strict separation between customer and staff interfaces."""

import re


FORBIDDEN_STAFF_FRAGMENTS = (
    b"/dashboard",
    b"/orders",
    b"/current-orders",
    b"/phone-order",
    b"/search-order",
    b"/products",
    b"/login",
    b"/logout",
    b"Dashboard",
    b">Orders<",
    b"Current Orders",
    b"New Phone Order",
    b"Search Orders",
)


def test_customer_templates_extend_customer_base_and_omit_staff_links(app):
    for template_name in ("home.html", "menu.html", "cart.html", "checkout.html", "order_success.html"):
        source, _, _ = app.jinja_env.loader.get_source(app.jinja_env, template_name)
        assert '{% extends "customer_base.html" %}' in source


def test_customer_pages_contain_no_staff_links(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids

    pages = [
        client.get("/shop/alpha"),
        client.get("/shop/alpha/menu"),
        client.get("/", base_url="https://alpha.example.test"),
        client.get("/menu", base_url="https://alpha.example.test"),
    ]

    set_cart(shop_id, product_id)
    pages.append(client.get("/shop/alpha/cart"))
    checkout = client.get("/shop/alpha/checkout")
    pages.append(checkout)

    key = re.search(br'name="checkout_key"\s+value="([^"]+)"', checkout.data).group(1).decode()
    confirm = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Storefront Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    pages.append(confirm)

    for response in pages:
        assert response.status_code == 200
        for fragment in FORBIDDEN_STAFF_FRAGMENTS:
            assert fragment not in response.data, f"Unexpected {fragment!r} on customer page"


def test_login_has_no_public_signup_and_no_public_registration_routes_exist(client):
    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert b"sign up" not in login_page.data.lower()
    assert b"register" not in login_page.data.lower()
    assert b"create account" not in login_page.data.lower()

    for path in ("/register", "/signup", "/sign-up", "/provision", "/shops/new"):
        assert client.get(path).status_code == 404
        assert client.post(path).status_code == 404


def test_customer_error_pages_never_show_staff_links_even_when_staff_logged_in(
    app, client, login, set_cart, shop_ids, public_csrf_token
):
    assert login().status_code == 302

    pages = [
        client.get("/shop/nonexistent"),
        client.get("/shop/alpha/cart"),
        client.post("/shop/alpha/add-to-cart", data={"quantity": "500"}),
        client.get("/nonexistent-shop-path", base_url="https://unknown.example.test"),
    ]
    for response in pages:
        for fragment in FORBIDDEN_STAFF_FRAGMENTS:
            assert fragment not in response.data, f"Unexpected {fragment!r} on customer error page"
