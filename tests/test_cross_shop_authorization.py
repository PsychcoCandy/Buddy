"""Regression tests for staff isolation between two shops."""

from datetime import datetime
from decimal import Decimal
import re

from werkzeug.security import generate_password_hash

from database import Customer, Order, OrderItem, Product, Shop, User, db


ALPHA_STAFF_EMAIL = "staff@alpha.test"
BETA_STAFF_EMAIL = "staff@beta.test"
STAFF_PASSWORD = "cross-shop-test-password"
BETA_ORDER_NUMBER = 7001


def seed_second_shop_staff_and_order(app):
    """Create separate active staff accounts and an order owned by Shop B."""
    with app.app_context():
        alpha_shop = Shop.query.filter_by(subdomain="alpha").one()
        alpha_staff = User(
            shop_id=alpha_shop.id,
            name="Alpha Staff",
            email=ALPHA_STAFF_EMAIL,
            password_hash=generate_password_hash(STAFF_PASSWORD),
            role="staff",
            active=True,
            created_at=datetime.now()
        )
        beta_shop = Shop(
            name="Beta Meats",
            subdomain="beta",
            active=True,
            created_at=datetime.now()
        )
        db.session.add_all([alpha_staff, beta_shop])
        db.session.flush()

        beta_staff = User(
            shop_id=beta_shop.id,
            name="Beta Staff",
            email=BETA_STAFF_EMAIL,
            password_hash=generate_password_hash(STAFF_PASSWORD),
            role="staff",
            active=True,
            created_at=datetime.now()
        )
        beta_product = Product(
            shop_id=beta_shop.id,
            name="Beta Chicken",
            category="Chicken",
            price=Decimal("300.00"),
            active=True,
            created_at=datetime.now()
        )
        beta_customer = Customer(
            shop_id=beta_shop.id,
            name="Beta Customer",
            phone="9876543211",
            created_at=datetime.now()
        )
        db.session.add_all([beta_staff, beta_product, beta_customer])
        db.session.flush()

        beta_order = Order(
            order_number=BETA_ORDER_NUMBER,
            shop_id=beta_shop.id,
            customer_id=beta_customer.id,
            status="New",
            total=Decimal("150.00"),
            created_at=datetime.now(),
            updated_at=datetime.now()
        )
        db.session.add(beta_order)
        db.session.flush()
        db.session.add(OrderItem(
            order_id=beta_order.id,
            product_id=beta_product.id,
            quantity_grams=500,
            unit_price=Decimal("300.00"),
            line_total=Decimal("150.00")
        ))
        db.session.commit()

        return beta_shop.id, beta_order.id


def login_staff_and_get_csrf(client, email):
    login_page = client.get("/login")
    assert login_page.status_code == 200
    token_match = re.search(
        br'name="csrf_token"\s+value="([^"]+)"',
        login_page.data
    )
    assert token_match is not None

    response = client.post(
        "/login",
        data={
            "email": email,
            "password": STAFF_PASSWORD,
            "csrf_token": token_match.group(1).decode()
        }
    )
    assert response.status_code == 302

    assert client.get("/search-order").status_code == 200
    with client.session_transaction() as session:
        return session["csrf_token"]


def test_staff_cannot_view_or_search_another_shops_order(app, client):
    seed_second_shop_staff_and_order(app)
    alpha_token = login_staff_and_get_csrf(client, ALPHA_STAFF_EMAIL)

    details = client.get(f"/order/{BETA_ORDER_NUMBER}")
    order_search = client.post(
        "/search-order",
        data={"order_number": BETA_ORDER_NUMBER, "csrf_token": alpha_token}
    )
    customer_search = client.post(
        "/search-customer",
        data={"name": "Beta Customer", "csrf_token": alpha_token}
    )

    assert details.status_code == 404
    assert details.data == b"Order not found."
    assert order_search.status_code == 404
    assert order_search.data == b"Order not found."
    assert customer_search.status_code == 200
    assert b"No orders found for this customer." in customer_search.data
    # The submitted search term is echoed in the page heading, but no Shop B
    # order data is rendered for an Alpha staff session.
    assert b"9876543211" not in customer_search.data
    assert str(BETA_ORDER_NUMBER).encode() not in customer_search.data


def test_staff_cannot_update_another_shops_order(app, client):
    beta_shop_id, beta_order_id = seed_second_shop_staff_and_order(app)
    alpha_token = login_staff_and_get_csrf(client, ALPHA_STAFF_EMAIL)

    response = client.post(
        "/update-status",
        data={
            "order_number": BETA_ORDER_NUMBER,
            "status": "Confirmed",
            "csrf_token": alpha_token
        },
        headers={"Referer": "http://localhost/current-orders"}
    )

    assert response.status_code == 302
    with app.app_context():
        beta_order = db.session.get(Order, beta_order_id)
        assert beta_order.shop_id == beta_shop_id
        assert beta_order.status == "New"


def test_staff_can_view_and_update_their_own_shops_order(app):
    _, beta_order_id = seed_second_shop_staff_and_order(app)
    beta_client = app.test_client()
    beta_token = login_staff_and_get_csrf(beta_client, BETA_STAFF_EMAIL)

    details = beta_client.get(f"/order/{BETA_ORDER_NUMBER}")
    update = beta_client.post(
        "/update-status",
        data={
            "order_number": BETA_ORDER_NUMBER,
            "status": "Confirmed",
            "csrf_token": beta_token
        },
        headers={"Referer": "http://localhost/current-orders"}
    )

    assert details.status_code == 200
    assert b"Beta Customer" in details.data
    assert update.status_code == 302
    with app.app_context():
        assert db.session.get(Order, beta_order_id).status == "Confirmed"
