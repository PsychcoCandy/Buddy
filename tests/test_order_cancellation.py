"""Tests for order cancellation workflow, eligible statuses, reason, and timestamp."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

import web_app
from database import Customer, Order, OrderItem, Product, Shop, db, utc_now


def seed_order_with_status(app, order_number, status, fulfillment_type="delivery"):
    with app.app_context():
        shop = Shop.query.filter_by(subdomain="alpha").one()
        product = Product.query.filter_by(shop_id=shop.id).one()
        customer = Customer(
            shop_id=shop.id,
            name="Cancel Test Customer",
            phone=f"987654{order_number:04d}",
            created_at=utc_now(),
        )
        db.session.add(customer)
        db.session.flush()
        order = Order(
            order_number=order_number,
            shop_id=shop.id,
            customer_id=customer.id,
            customer_name="Cancel Test Customer",
            fulfillment_type=fulfillment_type,
            delivery_address="10 MG Road" if fulfillment_type == "delivery" else None,
            status=status,
            total=Decimal("120.00"),
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db.session.add(order)
        db.session.flush()
        db.session.add(OrderItem(
            order_id=order.id,
            product_id=product.id,
            product_name=product.name,
            quantity_grams=500,
            unit_price=Decimal("240.00"),
            line_total=Decimal("120.00"),
        ))
        db.session.commit()
        return order.id


@pytest.mark.parametrize(
    ("initial_status", "fulfillment_type"),
    [
        ("New", "delivery"),
        ("Confirmed", "delivery"),
        ("Preparing", "delivery"),
        ("Ready", "delivery"),
        ("Ready", "pickup"),
    ],
)
def test_staff_can_cancel_eligible_orders_with_reason_and_timestamp(
    app, client, csrf_token, monkeypatch, initial_status, fulfillment_type
):
    fixed_utc = datetime(2026, 12, 30, 16, 45, 0)
    monkeypatch.setattr(web_app, "utc_now", lambda: fixed_utc)
    order_id = seed_order_with_status(app, 501, initial_status, fulfillment_type)

    res = client.post(
        "/update-status",
        data={
            "order_number": "501",
            "status": "Cancelled",
            "cancellation_reason": "Customer requested cancellation",
            "csrf_token": csrf_token,
        },
        headers={"Referer": "http://localhost/current-orders"},
    )
    assert res.status_code == 302

    with app.app_context():
        order = db.session.get(Order, order_id)
        assert order.status == "Cancelled"
        assert order.cancellation_reason == "Customer requested cancellation"
        assert order.cancelled_at == fixed_utc

    for path in ("/dashboard", "/orders", "/order/501"):
        page = client.get(path)
        assert page.status_code == 200
        assert b"Customer requested cancellation" in page.data
        assert b"30 Dec 2026, 10:15 PM IST" in page.data


@pytest.mark.parametrize("reason", ["", "   ", "R" * 501])
def test_cancellation_requires_non_empty_reason_up_to_500_chars(
    app, client, csrf_token, reason
):
    order_id = seed_order_with_status(app, 502, "Confirmed", "delivery")

    res = client.post(
        "/update-status",
        data={
            "order_number": "502",
            "status": "Cancelled",
            "cancellation_reason": reason,
            "csrf_token": csrf_token,
        },
    )
    assert res.status_code == 400
    assert b"Cancellation reason" in res.data or b"cancellation reason" in res.data
    with app.app_context():
        order = db.session.get(Order, order_id)
        assert order.status == "Confirmed"
        assert order.cancellation_reason is None
        assert order.cancelled_at is None


@pytest.mark.parametrize("disallowed_status", ["Out for Delivery", "Delivered"])
def test_out_for_delivery_and_delivered_orders_cannot_be_cancelled(
    app, client, csrf_token, disallowed_status
):
    order_id = seed_order_with_status(app, 503, disallowed_status, "delivery")

    res = client.post(
        "/update-status",
        data={
            "order_number": "503",
            "status": "Cancelled",
            "cancellation_reason": "Too late to cancel",
            "csrf_token": csrf_token,
        },
    )
    assert res.status_code == 302
    with app.app_context():
        order = db.session.get(Order, order_id)
        assert order.status == disallowed_status
        assert order.cancellation_reason is None
        assert order.cancelled_at is None


def test_current_orders_ui_asks_confirmation_and_reason_only_on_eligible_orders(
    app, client, login
):
    seed_order_with_status(app, 601, "Confirmed", "delivery")
    seed_order_with_status(app, 602, "Out for Delivery", "delivery")
    assert login().status_code == 302

    page = client.get("/current-orders")
    assert page.status_code == 200
    assert b'name="cancellation_reason"' in page.data
    assert b"Confirm Cancel" in page.data
    assert b"Are you sure you want to cancel this order?" in page.data

    data = client.get("/current-orders/data").get_json()["orders"]
    by_num = {order["order_number"]: order for order in data}
    assert any(a["status"] == "Cancelled" for a in by_num[601]["actions"])
    assert not any(a["status"] == "Cancelled" for a in by_num[602]["actions"])
