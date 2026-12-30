"""Tests for HTML error pages, inline form errors with preserved input, and expired sessions."""

import re


def checkout_key_for_alpha(client):
    res = client.get("/shop/alpha/checkout")
    assert res.status_code == 200
    return re.search(br'name="checkout_key"\s+value="([^"]+)"', res.data).group(1).decode()


def test_login_form_error_keeps_email_and_never_echoes_password(client):
    assert client.get("/login").status_code == 200
    with client.session_transaction() as session:
        token = session["csrf_token"]

    res = client.post(
        "/login",
        data={
            "email": "owner@alpha.test",
            "password": "secret-wrong-password",
            "csrf_token": token,
        },
    )

    assert res.status_code == 401
    assert b"Invalid email or password." in res.data
    assert b'value="owner@alpha.test"' in res.data
    assert b"secret-wrong-password" not in res.data


def test_checkout_form_error_renders_inline_and_preserves_typed_values(
    client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key = checkout_key_for_alpha(client)

    res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Typed Customer",
            "phone": "12345",  # invalid phone
            "fulfillment_type": "delivery",
            "delivery_address": "78 Residency Road",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )

    assert res.status_code == 400
    assert b"<!DOCTYPE html>" in res.data
    assert b"Invalid phone number." in res.data
    assert b"Typed Customer" in res.data
    assert b"12345" in res.data
    assert b"78 Residency Road" in res.data
    assert b"checked" in res.data


def test_menu_and_cart_errors_render_inline_and_keep_typed_quantity(
    client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids

    bad_menu = client.post(
        "/shop/alpha/add-to-cart",
        data={
            "product_id": str(product_id),
            "quantity": "100001",
            "cart_revision": "0",
            "csrf_token": public_csrf_token,
        },
    )
    assert bad_menu.status_code == 400
    assert b"<!DOCTYPE html>" in bad_menu.data
    assert b"Invalid quantity." in bad_menu.data
    assert b'value="100001"' in bad_menu.data

    set_cart(shop_id, product_id)
    bad_cart = client.post(
        "/shop/alpha/update-cart",
        data={
            "product_id": str(product_id),
            "quantity": "999999",
            "cart_revision": "0",
            "csrf_token": public_csrf_token,
        },
    )
    assert bad_cart.status_code == 400
    assert b"<!DOCTYPE html>" in bad_cart.data
    assert b"Invalid quantity." in bad_cart.data
    assert b'value="999999"' in bad_cart.data


def test_search_order_errors_render_inline_with_typed_values_and_status(
    client, csrf_token
):
    invalid_num = client.post(
        "/search-order",
        data={"order_number": "abc", "csrf_token": csrf_token},
    )
    assert invalid_num.status_code == 400
    assert b"<!DOCTYPE html>" in invalid_num.data
    assert b"Invalid order number." in invalid_num.data
    assert b'value="abc"' in invalid_num.data

    missing_order = client.post(
        "/search-order",
        data={"order_number": "99999", "csrf_token": csrf_token},
    )
    assert missing_order.status_code == 404
    assert b"<!DOCTYPE html>" in missing_order.data
    assert b"Order not found." in missing_order.data
    assert b'value="99999"' in missing_order.data

    empty_name = client.post(
        "/search-customer",
        data={"name": "   ", "csrf_token": csrf_token},
    )
    assert empty_name.status_code == 400
    assert b"<!DOCTYPE html>" in empty_name.data
    assert b"Customer name is required." in empty_name.data


def test_csrf_and_expired_staff_session_return_refresh_page(client):
    csrf_fail = client.post("/shop/alpha/add-to-cart", data={"quantity": "500"})
    assert csrf_fail.status_code == 400
    assert b"<!DOCTYPE html>" in csrf_fail.data
    assert b"refresh and try again" in csrf_fail.data.lower()
    # Must never leak staff links on customer error pages
    assert b"/dashboard" not in csrf_fail.data

    # Expired staff session on POST returns 401 refresh page instead of silent redirect
    expired_post = client.post("/update-status", data={"order_number": "1", "status": "Confirmed"})
    assert expired_post.status_code == 401
    assert b"<!DOCTYPE html>" in expired_post.data
    assert b"refresh and try again" in expired_post.data.lower()
