"""Input and redirect safety coverage for staff order status updates."""

from datetime import datetime
from decimal import Decimal

import pytest

from database import Customer, Order, OrderItem, Product, Shop, db


ORDER_NUMBER = 8001


def seed_alpha_order(app):
    with app.app_context():
        shop = Shop.query.filter_by(subdomain="alpha").one()
        product = Product.query.filter_by(shop_id=shop.id).one()
        customer = Customer(
            shop_id=shop.id,
            name="Status Test Customer",
            phone="9876543212",
            created_at=datetime.now()
        )
        db.session.add(customer)
        db.session.flush()

        order = Order(
            order_number=ORDER_NUMBER,
            shop_id=shop.id,
            customer_id=customer.id,
            status="New",
            total=Decimal("120.00"),
            created_at=datetime.now(),
            updated_at=datetime.now()
        )
        db.session.add(order)
        db.session.flush()
        db.session.add(OrderItem(
            order_id=order.id,
            product_id=product.id,
            quantity_grams=500,
            unit_price=Decimal("240.00"),
            line_total=Decimal("120.00")
        ))
        db.session.commit()
        return order.id


def status_update(client, token, data=None, headers=None):
    form_data = {"csrf_token": token}
    if data:
        form_data.update(data)
    return client.post("/update-status", data=form_data, headers=headers)


@pytest.mark.parametrize("order_number", [None, "", "abc", "0", "-1", "1.5"])
def test_malformed_order_number_redirects_safely_without_mutation(
    app, client, csrf_token, order_number
):
    order_id = seed_alpha_order(app)
    data = {"status": "Confirmed"}
    if order_number is not None:
        data["order_number"] = order_number

    response = status_update(client, csrf_token, data)

    assert response.status_code == 302
    assert response.headers["Location"] == "/current-orders"
    with app.app_context():
        assert db.session.get(Order, order_id).status == "New"


@pytest.mark.parametrize("status", [None, "", "Not a real status"])
def test_missing_or_invalid_status_redirects_safely_without_mutation(
    app, client, csrf_token, status
):
    order_id = seed_alpha_order(app)
    data = {"order_number": str(ORDER_NUMBER)}
    if status is not None:
        data["status"] = status

    response = status_update(client, csrf_token, data)

    assert response.status_code == 302
    assert response.headers["Location"] == "/current-orders"
    with app.app_context():
        assert db.session.get(Order, order_id).status == "New"


def test_missing_referrer_uses_safe_current_orders_fallback(
    app, client, csrf_token
):
    order_id = seed_alpha_order(app)

    response = status_update(
        client,
        csrf_token,
        {"order_number": str(ORDER_NUMBER), "status": "Confirmed"}
    )

    assert response.status_code == 302
    assert response.headers["Location"] == "/current-orders"
    with app.app_context():
        assert db.session.get(Order, order_id).status == "Confirmed"


def test_unsafe_external_referrer_uses_safe_current_orders_fallback(
    app, client, csrf_token
):
    order_id = seed_alpha_order(app)

    response = status_update(
        client,
        csrf_token,
        {"order_number": str(ORDER_NUMBER), "status": "Confirmed"},
        headers={"Referer": "https://attacker.example/redirect-target"}
    )

    assert response.status_code == 302
    assert response.headers["Location"] == "/current-orders"
    with app.app_context():
        assert db.session.get(Order, order_id).status == "Confirmed"


def test_same_origin_referrer_is_preserved_for_valid_status_update(
    app, client, csrf_token
):
    order_id = seed_alpha_order(app)

    response = status_update(
        client,
        csrf_token,
        {"order_number": str(ORDER_NUMBER), "status": "Confirmed"},
        headers={"Referer": "http://localhost/dashboard?status=New"}
    )

    assert response.status_code == 302
    assert response.headers["Location"] == "/dashboard?status=New"
    with app.app_context():
        assert db.session.get(Order, order_id).status == "Confirmed"
