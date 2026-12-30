"""Tests for per-order customer_name snapshots and name search."""

import re

from database import Customer, Order


def prepare_checkout_key(client):
    response = client.get("/shop/alpha/checkout")
    assert response.status_code == 200
    match = re.search(br'name="checkout_key"\s+value="([^"]+)"', response.data)
    assert match is not None
    return match.group(1).decode()


def login_staff_csrf(app):
    staff_client = app.test_client()
    login_page = staff_client.get("/login")
    assert login_page.status_code == 200
    with staff_client.session_transaction() as session:
        token = session["csrf_token"]
    res = staff_client.post(
        "/login",
        data={
            "email": "owner@alpha.test",
            "password": "correct-test-password",
            "csrf_token": token,
        },
    )
    assert res.status_code == 302
    assert staff_client.get("/search-order").status_code == 200
    with staff_client.session_transaction() as session:
        return staff_client, session["csrf_token"]


def test_new_order_with_different_name_does_not_alter_older_order_views_or_search(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids

    set_cart(shop_id, product_id)
    first_key = prepare_checkout_key(client)
    first_res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "First Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": first_key,
            "csrf_token": public_csrf_token,
        },
    )
    assert first_res.status_code == 200

    # Place a second order from the same durable cart with a new name.
    added = client.post(
        "/shop/alpha/add-to-cart",
        data={
            "product_id": str(product_id),
            "quantity": "500",
            "cart_revision": "1",
            "csrf_token": public_csrf_token,
        },
    )
    assert added.status_code == 302
    second_key = prepare_checkout_key(client)
    second_res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Second Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": second_key,
            "csrf_token": public_csrf_token,
        },
    )
    assert second_res.status_code == 200

    with app.app_context():
        customer = Customer.query.filter_by(shop_id=shop_id, phone="9876543210").one()
        assert customer.name == "Second Customer"
        order1 = Order.query.filter_by(order_number=1).one()
        order2 = Order.query.filter_by(order_number=2).one()
        assert order1.customer_name == "First Customer"
        assert order2.customer_name == "Second Customer"

    # Resubmitting the first order confirmation still shows "First Customer".
    retry_first = client.post(
        "/shop/alpha/place-order",
        data={"checkout_key": first_key, "csrf_token": public_csrf_token},
    )
    assert retry_first.status_code == 200
    assert b"First Customer" in retry_first.data
    assert b"Second Customer" not in retry_first.data

    staff_client, staff_csrf = login_staff_csrf(app)

    # Order details for each order reflect its own snapshot name.
    details1 = staff_client.get("/order/1")
    details2 = staff_client.get("/order/2")
    assert b"First Customer" in details1.data
    assert b"Second Customer" not in details1.data
    assert b"Second Customer" in details2.data
    assert b"First Customer" not in details2.data

    # Dashboard, orders, and current-orders still show First Customer for Order #1.
    for path in ("/dashboard", "/orders", "/current-orders"):
        page = staff_client.get(path)
        assert page.status_code == 200
        assert b"First Customer" in page.data
        assert b"Second Customer" in page.data

    # Search by First Customer returns only Order #1, and vice versa.
    search_first = staff_client.post(
        "/search-customer",
        data={"name": "first customer", "csrf_token": staff_csrf},
    )
    assert search_first.status_code == 200
    assert b"Order #1" in search_first.data
    assert b"Order #2" not in search_first.data

    search_second = staff_client.post(
        "/search-customer",
        data={"name": "second customer", "csrf_token": staff_csrf},
    )
    assert search_second.status_code == 200
    assert b"Order #2" in search_second.data
    assert b"Order #1" not in search_second.data
