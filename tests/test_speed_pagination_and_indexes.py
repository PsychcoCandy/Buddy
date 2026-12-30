"""Tests for order pagination (25/page), SQL aggregations, N+1 prevention, and indexes."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import event, inspect

from database import Customer, Order, OrderItem, Product, Shop, db


def _login_owner(client):
    res = client.get("/login")
    assert res.status_code == 200
    with client.session_transaction() as sess:
        token = sess["csrf_token"]
    post = client.post(
        "/login",
        data={
            "email": "owner@alpha.test",
            "password": "correct-test-password",
            "csrf_token": token,
        },
    )
    assert post.status_code == 302
    assert client.get("/search-order").status_code == 200
    with client.session_transaction() as sess:
        return sess["csrf_token"]


def _seed_many_orders(app, shop_id, chicken_id, count=30, base_time=None):
    base = base_time or datetime(2026, 12, 30, 8, 0, 0)
    with app.app_context():
        chicken = db.session.get(Product, chicken_id)
        for idx in range(1, count + 1):
            phone = f"987650{idx:04d}"
            cust = Customer(
                shop_id=shop_id,
                name="Bulk Customer",
                phone=phone,
                created_at=base + timedelta(minutes=idx),
            )
            db.session.add(cust)
            db.session.flush()
            order = Order(
                order_number=1000 + idx,
                shop_id=shop_id,
                customer_id=cust.id,
                customer_name="Bulk Customer",
                fulfillment_type="pickup",
                status="Confirmed" if idx <= 28 else "Delivered",
                total=Decimal("120.00"),
                created_at=base + timedelta(minutes=idx),
                updated_at=base + timedelta(minutes=idx),
            )
            db.session.add(order)
            db.session.flush()
            db.session.add(
                OrderItem(
                    order_id=order.id,
                    product_id=chicken.id,
                    product_name=chicken.name,
                    quantity_grams=500,
                    unit_price=Decimal("240.00"),
                    line_total=Decimal("120.00"),
                )
            )
        db.session.commit()


def test_order_lists_paginate_at_25_per_page(app, client, shop_ids, monkeypatch):
    shop_id, chicken_id = shop_ids
    _seed_many_orders(app, shop_id, chicken_id, count=30)

    monkeypatch.setattr(
        "web_app.get_local_day_utc_bounds",
        lambda local_date=None: (
            datetime(2026, 12, 30, 0, 0, 0),
            datetime(2026, 12, 31, 0, 0, 0),
        ),
    )

    staff_csrf = _login_owner(client)

    # /orders page 1 has 25 orders (newest 1030..1006); page 2 has remaining 5 (1005..1001)
    orders_p1 = client.get("/orders")
    assert orders_p1.status_code == 200
    assert orders_p1.data.count(b'class="order-card"') == 25
    assert b"Order #1030" in orders_p1.data
    assert b"Order #1005" not in orders_p1.data
    assert b"Page 1 of 2 (30 orders)" in orders_p1.data
    assert b"Next" in orders_p1.data

    orders_p2 = client.get("/orders?page=2")
    assert orders_p2.status_code == 200
    assert orders_p2.data.count(b'class="order-card"') == 5
    assert b"Order #1005" in orders_p2.data
    assert b"Order #1001" in orders_p2.data
    assert b"Order #1030" not in orders_p2.data
    assert b"Page 2 of 2 (30 orders)" in orders_p2.data

    # /dashboard shows full-day SQL summary across all 30 orders while paginating list to 25
    dash_p1 = client.get("/dashboard")
    assert dash_p1.status_code == 200
    assert dash_p1.data.count(b'class="order-card"') == 25
    assert b"3600.00" in dash_p1.data  # 30 * 120.00
    assert b"15 kg" in dash_p1.data  # 30 * 500 g
    dash_p2 = client.get("/dashboard?page=2")
    assert dash_p2.data.count(b'class="order-card"') == 5

    # /current-orders excludes 2 Delivered orders -> 28 active (25 page 1, 3 page 2)
    curr_p1 = client.get("/current-orders")
    assert curr_p1.status_code == 200
    assert b"Page 1 of 2 (28 orders)" in curr_p1.data
    curr_data_p2 = client.get("/current-orders/data?page=2").get_json()
    assert curr_data_p2["page"] == 2
    assert curr_data_p2["total_pages"] == 2
    assert curr_data_p2["total_orders"] == 28
    assert len(curr_data_p2["orders"]) == 3

    # /search-customer paginates 25 on POST and serves page 2 on GET
    cust_p1 = client.post(
        "/search-customer",
        data={"name": "Bulk Customer", "csrf_token": staff_csrf},
    )
    assert cust_p1.status_code == 200
    assert cust_p1.data.count(b'class="order-card"') == 25
    assert b"Page 1 of 2 (30 orders)" in cust_p1.data

    cust_p2 = client.get("/search-customer?name=Bulk+Customer&page=2")
    assert cust_p2.status_code == 200
    assert cust_p2.data.count(b'class="order-card"') == 5


def test_order_lists_and_dashboard_avoid_n_plus_1_queries(app, client, shop_ids):
    shop_id, chicken_id = shop_ids
    _seed_many_orders(
        app,
        shop_id,
        chicken_id,
        count=25,
        base_time=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1),
    )
    _login_owner(client)

    sql_statements = []

    def count_queries(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql_statements.append(statement)

    with app.app_context():
        event.listen(db.engine, "before_cursor_execute", count_queries)
        try:
            sql_statements.clear()
            assert client.get("/orders").status_code == 200
            orders_queries = len(sql_statements)

            sql_statements.clear()
            assert client.get("/dashboard").status_code == 200
            dash_queries = len(sql_statements)

            sql_statements.clear()
            assert client.get("/current-orders").status_code == 200
            current_queries = len(sql_statements)
        finally:
            event.remove(db.engine, "before_cursor_execute", count_queries)

    # With 25 orders (plus customers & items), O(1) eager loading stays well under 15 queries.
    assert orders_queries <= 10
    assert dash_queries <= 15
    assert current_queries <= 10


def test_performance_indexes_exist_in_schema_and_migration(app):
    with app.app_context():
        inspector = inspect(db.engine)
        orders_idx = {idx["name"] for idx in inspector.get_indexes("orders")}
        items_idx = {idx["name"] for idx in inspector.get_indexes("order_items")}
        products_idx = {idx["name"] for idx in inspector.get_indexes("products")}
        carts_idx = {idx["name"] for idx in inspector.get_indexes("shopping_carts")}

    assert {
        "ix_orders_shop_created_at",
        "ix_orders_shop_status_created_at",
        "ix_orders_customer_id",
    }.issubset(orders_idx)
    assert {"ix_order_items_order_id", "ix_order_items_product_id"}.issubset(items_idx)
    assert "ix_products_shop_active" in products_idx
    assert "ix_shopping_carts_updated_at" in carts_idx
