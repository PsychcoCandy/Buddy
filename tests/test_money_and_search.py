"""Tests for Decimal monetary accuracy/formatting and safe partial customer search."""

from datetime import datetime
from decimal import Decimal

from database import Customer, Order, OrderItem, Product, db
from buddy.cart import build_cart_items, calculate_cart_total


def _login_staff(client):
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


def test_decimal_everywhere_and_two_decimal_display(
    app, client, set_cart, shop_ids
):
    shop_id, product_id = shop_ids
    with app.app_context():
        product = db.session.get(Product, product_id)
        product.price = Decimal("299.99")
        assert isinstance(product.price_per_kg, Decimal)
        assert product.price_per_kg == Decimal("299.99")

        other = Product(
            shop_id=shop_id,
            name="Whole Price Cut",
            category="Chicken",
            price=Decimal("240.00"),
            active=True,
            created_at=datetime(2026, 12, 30, 10, 0, 0),
        )
        db.session.add(other)
        db.session.commit()

    # Home displays category links without product cards; menu displays every price with 2 decimal places
    home = client.get("/shop/alpha")
    assert home.status_code == 200
    assert b"product-card" not in home.data

    menu = client.get("/shop/alpha/menu")
    assert menu.status_code == 200
    assert "₹240.00/kg".encode("utf-8") in menu.data
    assert "₹299.99/kg".encode("utf-8") in menu.data
    assert "₹240.0/kg".encode("utf-8") not in menu.data
    assert "₹240/kg".encode("utf-8") not in menu.data

    # Cart calculations use exact Decimal arithmetic (no float rounding drift)
    set_cart(shop_id, product_id, quantity=333)
    cart_res = client.get("/shop/alpha/cart")
    assert cart_res.status_code == 200
    # 299.99 * 333 / 1000 = 99.89667 -> 99.90
    assert "₹99.90".encode("utf-8") in cart_res.data

    with app.app_context():
        shop_dict = {"shop_id": shop_id, "subdomain": "alpha"}
        from database import ShoppingCart
        cart = ShoppingCart.query.filter_by(shop_id=shop_id).one()
        items, _ = build_cart_items(shop_dict, cart=cart)
        assert isinstance(items[0]["price"], Decimal)
        total = calculate_cart_total(items)
        assert isinstance(total, Decimal)
        assert total == Decimal("99.90")


def test_customer_search_is_partial_case_insensitive_and_escapes_wildcards(
    app, client, shop_ids
):
    shop_id, product_id = shop_ids
    now = datetime(2026, 12, 30, 12, 0, 0)
    with app.app_context():
        product = db.session.get(Product, product_id)
        samples = [
            (701, "9876540001", "Ravi Shankar"),
            (702, "9876540002", "100% Natural Buyer"),
            (703, "9876540003", "1000 Buyer"),
            (704, "9876540004", "Test_User"),
            (705, "9876540005", "TestAUser"),
        ]
        for num, phone, cust_name in samples:
            c = Customer(shop_id=shop_id, name=cust_name, phone=phone, created_at=now)
            db.session.add(c)
            db.session.flush()
            o = Order(
                order_number=num,
                shop_id=shop_id,
                customer_id=c.id,
                customer_name=cust_name,
                fulfillment_type="pickup",
                status="Confirmed",
                total=Decimal("240.00"),
                created_at=now,
                updated_at=now,
            )
            db.session.add(o)
            db.session.flush()
            db.session.add(
                OrderItem(
                    order_id=o.id,
                    product_id=product.id,
                    product_name=product.name,
                    quantity_grams=1000,
                    unit_price=Decimal("240.00"),
                    line_total=Decimal("240.00"),
                )
            )
        db.session.commit()

    csrf_token = _login_staff(client)

    # Partial, case-insensitive match
    partial = client.post(
        "/search-customer",
        data={"name": "shAn", "csrf_token": csrf_token},
    )
    assert partial.status_code == 200
    assert b"Order #701" in partial.data
    assert b"Order #702" not in partial.data

    # Literal '%' does not match arbitrary names like 'Ravi Shankar' or '1000 Buyer'
    pct = client.post(
        "/search-customer",
        data={"name": "100%", "csrf_token": csrf_token},
    )
    assert pct.status_code == 200
    assert b"Order #702" in pct.data
    assert b"Order #703" not in pct.data
    assert b"Order #701" not in pct.data

    # Literal '_' does not match arbitrary single character like 'TestAUser'
    underscore = client.post(
        "/search-customer",
        data={"name": "test_u", "csrf_token": csrf_token},
    )
    assert underscore.status_code == 200
    assert b"Order #704" in underscore.data
    assert b"Order #705" not in underscore.data
