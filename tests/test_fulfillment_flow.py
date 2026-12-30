"""Tests for delivery vs pickup checkout choices, validation, and status flows."""

from datetime import datetime
from decimal import Decimal
import re

import pytest

from database import Customer, Order, OrderItem, Product, Shop, ShoppingCartItem, db, utc_now


def checkout_key_for_alpha(client):
    response = client.get("/shop/alpha/checkout")
    assert response.status_code == 200
    match = re.search(br'name="checkout_key"\s+value="([^"]+)"', response.data)
    assert match is not None
    return match.group(1).decode(), response


def test_checkout_page_renders_required_fulfillment_choices_and_address(
    client, set_cart, shop_ids
):
    set_cart(*shop_ids)
    _, response = checkout_key_for_alpha(client)

    assert b'name="fulfillment_type"' in response.data
    assert b'value="delivery"' in response.data
    assert b'value="pickup"' in response.data
    assert b'name="delivery_address"' in response.data
    assert b'maxlength="500"' in response.data


@pytest.mark.parametrize("fulfillment_type", [None, "", "drone"])
def test_missing_or_invalid_fulfillment_choice_is_rejected_and_preserves_cart(
    app, client, set_cart, shop_ids, public_csrf_token, fulfillment_type
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key, _ = checkout_key_for_alpha(client)
    data = {
        "name": "Test Customer",
        "phone": "9876543210",
        "csrf_token": public_csrf_token,
        "checkout_key": key,
    }
    if fulfillment_type is not None:
        data["fulfillment_type"] = fulfillment_type

    response = client.post("/shop/alpha/place-order", data=data)

    assert response.status_code == 400
    assert b"Please choose delivery or pickup." in response.data
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    with app.app_context():
        assert Order.query.count() == 0
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).one().quantity_grams == 500


@pytest.mark.parametrize(
    ("address", "expected_message"),
    [
        ("", b"Delivery address is required."),
        ("   \n  ", b"Delivery address is required."),
        ("A" * 501, b"Delivery address must be at most 500 characters."),
    ],
)
def test_delivery_requires_valid_address_up_to_500_chars(
    app, client, set_cart, shop_ids, public_csrf_token, address, expected_message
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key, _ = checkout_key_for_alpha(client)

    response = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Test Customer",
            "phone": "9876543210",
            "fulfillment_type": "delivery",
            "delivery_address": address,
            "csrf_token": public_csrf_token,
            "checkout_key": key,
        },
    )

    assert response.status_code == 400
    assert expected_message in response.data
    with app.app_context():
        assert Order.query.count() == 0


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


def test_delivery_order_saves_and_displays_address_everywhere(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key, _ = checkout_key_for_alpha(client)
    address = "42 Market Street, " + ("X" * 482)
    assert len(address) == 500

    confirm = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Delivery Customer",
            "phone": "9876543210",
            "fulfillment_type": "delivery",
            "delivery_address": address,
            "csrf_token": public_csrf_token,
            "checkout_key": key,
        },
    )

    assert confirm.status_code == 200
    assert b"Delivery" in confirm.data
    assert address.encode() in confirm.data

    with app.app_context():
        order = Order.query.one()
        assert order.fulfillment_type == "delivery"
        assert order.delivery_address == address
        order_number = order.order_number

    staff_client, staff_csrf = login_staff_csrf(app)
    for path in ("/dashboard", "/orders", "/current-orders", f"/order/{order_number}"):
        page = staff_client.get(path)
        assert page.status_code == 200
        assert b"Delivery" in page.data
        assert address.encode() in page.data

    search = staff_client.post(
        "/search-customer",
        data={"name": "Delivery Customer", "csrf_token": staff_csrf},
    )
    assert search.status_code == 200
    assert b"Delivery" in search.data
    assert address.encode() in search.data


def test_pickup_order_ignores_address_and_transitions_ready_to_picked_up(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key, _ = checkout_key_for_alpha(client)

    confirm = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Pickup Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "delivery_address": "Should not be stored",
            "csrf_token": public_csrf_token,
            "checkout_key": key,
        },
    )

    assert confirm.status_code == 200
    assert b"Pickup" in confirm.data
    assert b"Should not be stored" not in confirm.data

    with app.app_context():
        order = Order.query.one()
        assert order.fulfillment_type == "pickup"
        assert order.delivery_address is None
        order_number = order.order_number

    staff_client, staff_csrf = login_staff_csrf(app)
    for next_status in ("Confirmed", "Preparing", "Ready"):
        res = staff_client.post(
            "/update-status",
            data={
                "order_number": str(order_number),
                "status": next_status,
                "csrf_token": staff_csrf,
            },
        )
        assert res.status_code == 302

    # Ready pickup pages must label the Delivered transition as "Picked Up"
    current_page = staff_client.get("/current-orders")
    dash_page = staff_client.get("/dashboard")
    assert b"Picked Up" in current_page.data
    assert b"Out for Delivery" not in current_page.data
    assert b"Picked Up" in dash_page.data

    # Out for Delivery is rejected for pickup orders
    invalid = staff_client.post(
        "/update-status",
        data={
            "order_number": str(order_number),
            "status": "Out for Delivery",
            "csrf_token": staff_csrf,
        },
    )
    assert invalid.status_code == 302
    with app.app_context():
        assert Order.query.one().status == "Ready"

    # Ready -> Delivered succeeds for pickup orders
    picked_up = staff_client.post(
        "/update-status",
        data={
            "order_number": str(order_number),
            "status": "Delivered",
            "csrf_token": staff_csrf,
        },
    )
    assert picked_up.status_code == 302
    with app.app_context():
        assert Order.query.one().status == "Delivered"

    details = staff_client.get(f"/order/{order_number}")
    assert b"Picked Up" in details.data


def test_delivery_order_rejects_ready_to_delivered_skip_and_keeps_delivery_flow(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key, _ = checkout_key_for_alpha(client)

    res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Delivery Flow",
            "phone": "9876543210",
            "fulfillment_type": "delivery",
            "delivery_address": "12 Oak Ave",
            "csrf_token": public_csrf_token,
            "checkout_key": key,
        },
    )
    assert res.status_code == 200
    with app.app_context():
        order_number = Order.query.one().order_number

    staff_client, staff_csrf = login_staff_csrf(app)
    for next_status in ("Confirmed", "Preparing", "Ready"):
        staff_client.post(
            "/update-status",
            data={
                "order_number": str(order_number),
                "status": next_status,
                "csrf_token": staff_csrf,
            },
        )

    skip = staff_client.post(
        "/update-status",
        data={
            "order_number": str(order_number),
            "status": "Delivered",
            "csrf_token": staff_csrf,
        },
    )
    assert skip.status_code == 302
    with app.app_context():
        assert Order.query.one().status == "Ready"

    for next_status in ("Out for Delivery", "Delivered"):
        staff_client.post(
            "/update-status",
            data={
                "order_number": str(order_number),
                "status": next_status,
                "csrf_token": staff_csrf,
            },
        )
    with app.app_context():
        assert Order.query.one().status == "Delivered"


def test_legacy_order_without_fulfillment_type_keeps_working(
    app, client, csrf_token
):
    with app.app_context():
        shop = Shop.query.filter_by(subdomain="alpha").one()
        product = Product.query.filter_by(shop_id=shop.id).one()
        customer = Customer(
            shop_id=shop.id,
            name="Legacy Customer",
            phone="9876543299",
            created_at=utc_now(),
        )
        db.session.add(customer)
        db.session.flush()
        legacy = Order(
            order_number=9001,
            shop_id=shop.id,
            customer_id=customer.id,
            fulfillment_type=None,
            delivery_address=None,
            status="Ready",
            total=Decimal("120.00"),
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db.session.add(legacy)
        db.session.flush()
        db.session.add(
            OrderItem(
                order_id=legacy.id,
                product_id=product.id,
                quantity_grams=500,
                unit_price=Decimal("240.00"),
                line_total=Decimal("120.00"),
            )
        )
        db.session.commit()

    for path in ("/dashboard", "/orders", "/current-orders", "/order/9001"):
        res = client.get(path)
        assert res.status_code == 200
        assert b"Legacy Customer" in res.data

    res = client.post(
        "/update-status",
        data={
            "order_number": "9001",
            "status": "Out for Delivery",
            "csrf_token": csrf_token,
        },
    )
    assert res.status_code == 302
    with app.app_context():
        assert Order.query.filter_by(order_number=9001).one().status == "Out for Delivery"
