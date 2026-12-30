"""Tests for UTC storage, local timezone display, IST day bounds, and dashboard metrics."""

from datetime import datetime, timezone
from decimal import Decimal
import re

import web_app
from database import Customer, Order, OrderItem, Product, Shop, db


def login_owner(app):
    client = app.test_client()
    assert client.get("/login").status_code == 200
    with client.session_transaction() as session:
        token = session["csrf_token"]
    res = client.post(
        "/login",
        data={
            "email": "owner@alpha.test",
            "password": "correct-test-password",
            "csrf_token": token,
        },
    )
    assert res.status_code == 302
    return client


def seed_order(shop_id, product, order_number, status, created_at_utc, quantity_grams=500):
    customer = Customer(
        shop_id=shop_id,
        name=f"Cust {order_number}",
        phone=f"9876500{order_number:03d}",
        created_at=created_at_utc,
    )
    db.session.add(customer)
    db.session.flush()
    unit_price = Decimal(product.price)
    line_total = (unit_price * Decimal(quantity_grams) / Decimal("1000")).quantize(
        Decimal("0.01")
    )
    order = Order(
        order_number=order_number,
        shop_id=shop_id,
        customer_id=customer.id,
        customer_name=customer.name,
        fulfillment_type="pickup",
        status=status,
        total=line_total,
        created_at=created_at_utc,
        updated_at=created_at_utc,
    )
    db.session.add(order)
    db.session.flush()
    db.session.add(OrderItem(
        order_id=order.id,
        product_id=product.id,
        product_name=product.name,
        quantity_grams=quantity_grams,
        unit_price=unit_price,
        line_total=line_total,
    ))
    return order


def test_new_orders_store_utc_and_display_local_time(
    app, client, set_cart, shop_ids, public_csrf_token, monkeypatch
):
    fixed_utc = datetime(2026, 12, 30, 16, 0, 0)  # 21:30 IST
    monkeypatch.setattr(web_app, "utc_now", lambda: fixed_utc)

    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    checkout = client.get("/shop/alpha/checkout")
    key = re.search(br'name="checkout_key"\s+value="([^"]+)"', checkout.data).group(1).decode()

    confirm = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "IST Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert confirm.status_code == 200
    assert b"30 Dec 2026, 09:30 PM IST" in confirm.data

    with app.app_context():
        order = Order.query.one()
        assert order.created_at == fixed_utc
        assert order.updated_at == fixed_utc

    owner_client = login_owner(app)
    for path in ("/orders", "/current-orders", "/order/1"):
        res = owner_client.get(path)
        assert res.status_code == 200
        assert b"30 Dec 2026, 09:30 PM IST" in res.data


def test_dashboard_today_uses_configured_timezone_and_exclusive_midnight_end(
    app, shop_ids, monkeypatch
):
    # Reference time: 2026-12-30 12:00 UTC -> 2026-12-30 17:30 IST.
    # In Asia/Kolkata (+05:30), 2026-12-30 spans:
    #   [2026-12-29 18:30:00 UTC, 2026-12-30 18:30:00 UTC)
    original_bounds = web_app.get_local_day_utc_bounds
    reference = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    start_utc, end_utc = original_bounds(reference_utc=reference)
    assert start_utc == datetime(2026, 12, 29, 18, 30, 0)
    assert end_utc == datetime(2026, 12, 30, 18, 30, 0)

    monkeypatch.setattr(
        web_app,
        "get_local_day_utc_bounds",
        lambda local_date=None, reference_utc=None: (start_utc, end_utc)
        if reference_utc is None and local_date is None
        else original_bounds(local_date=local_date, reference_utc=reference_utc),
    )

    shop_id, product_id = shop_ids
    with app.app_context():
        chicken = db.session.get(Product, product_id)
        # Just before IST start (yesterday 23:59:59 IST) -> excluded
        seed_order(shop_id, chicken, 1, "Confirmed", datetime(2026, 12, 29, 18, 29, 59))
        # Exactly at IST midnight start (00:00:00 IST) -> included
        seed_order(shop_id, chicken, 2, "Confirmed", datetime(2026, 12, 29, 18, 30, 0))
        # Just before next IST midnight (23:59:59 IST) -> included
        seed_order(shop_id, chicken, 3, "Delivered", datetime(2026, 12, 30, 18, 29, 59))
        # Exactly at next IST midnight (exclusive end) -> excluded
        seed_order(shop_id, chicken, 4, "Confirmed", datetime(2026, 12, 30, 18, 30, 0))
        db.session.commit()

    owner_client = login_owner(app)
    dash = owner_client.get("/dashboard")
    assert dash.status_code == 200
    assert b"Order #2" in dash.data
    assert b"Order #3" in dash.data
    assert b"Order #1" not in dash.data
    assert b"Order #4" not in dash.data
    # 2 countable orders of 500g * 240/kg = 240.00 total
    assert b"240.00" in dash.data
    assert b"1 kg" in dash.data

    # Changing BUDDY_TIMEZONE changes local day boundaries dynamically
    previous_tz = app.config["BUDDY_TIMEZONE"]
    try:
        app.config["BUDDY_TIMEZONE"] = "UTC"
        utc_start, utc_end = web_app.get_local_day_utc_bounds(
            reference_utc=datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        )
        assert utc_start == datetime(2026, 12, 30, 0, 0, 0)
        assert utc_end == datetime(2026, 12, 31, 0, 0, 0)
    finally:
        app.config["BUDDY_TIMEZONE"] = previous_tz


def test_dashboard_metrics_count_new_in_orders_only_and_exclude_cancelled(
    app, shop_ids, monkeypatch
):
    start = datetime(2026, 12, 29, 18, 30, 0)
    end = datetime(2026, 12, 30, 18, 30, 0)
    monkeypatch.setattr(web_app, "get_local_day_utc_bounds", lambda local_date=None: (start, end))

    shop_id, chicken_id = shop_ids
    with app.app_context():
        chicken = db.session.get(Product, chicken_id)
        mutton = Product(
            shop_id=shop_id,
            name="Test Mutton",
            category="Mutton",
            price=Decimal("600.00"),
            active=True,
            created_at=datetime(2026, 12, 30, 10, 0, 0),
        )
        db.session.add(mutton)
        db.session.flush()

        # New order: counted in Order Count, NOT in sales/qty/avg/best sellers.
        seed_order(shop_id, chicken, 10, "New", datetime(2026, 12, 30, 10, 0, 0), 1000)
        # Cancelled order: excluded from everything including Order Count.
        seed_order(shop_id, mutton, 11, "Cancelled", datetime(2026, 12, 30, 10, 5, 0), 1000)
        # Confirmed, Preparing, Ready, Out for Delivery, Delivered: counted in all metrics.
        seed_order(shop_id, chicken, 12, "Confirmed", datetime(2026, 12, 30, 10, 10, 0), 500)      # 120.00
        seed_order(shop_id, chicken, 13, "Preparing", datetime(2026, 12, 30, 10, 15, 0), 500)      # 120.00
        seed_order(shop_id, chicken, 14, "Ready", datetime(2026, 12, 30, 10, 20, 0), 500)          # 120.00
        seed_order(shop_id, chicken, 15, "Out for Delivery", datetime(2026, 12, 30, 10, 25, 0), 500) # 120.00
        seed_order(shop_id, mutton, 16, "Delivered", datetime(2026, 12, 30, 10, 30, 0), 500)       # 300.00
        db.session.commit()

    owner_client = login_owner(app)
    dash = owner_client.get("/dashboard")
    assert dash.status_code == 200
    body = dash.data.decode("utf-8")

    # Order count = 6 (New + 5 active/delivered; Cancelled excluded)
    assert "<h4>Orders</h4>\n            <p>6</p>" in body.replace("\r\n", "\n")
    # Chicken sold = 4 * 500g = 2 kg (New 1000g excluded); Mutton sold = 500 g (Cancelled 1000g excluded)
    assert "Chicken: 2 kg" in body
    assert "Mutton: 500 g" in body
    # Total sales = 4*120 + 300 = 780.00
    assert "₹780.00" in body
    # Average order = 780 / 5 = 156.00 (NOT divided by 6 or 7!)
    assert "₹156.00" in body
    # Best sellers: Test Chicken = 2000 g, Test Mutton = 500 g (New & Cancelled excluded)
    assert "2000 g sold" in body
    assert "500 g sold" in body
