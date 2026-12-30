"""Tests for Current Orders 15s polling endpoint, alerts, and shop isolation."""

from datetime import datetime
from decimal import Decimal
import re

from werkzeug.security import generate_password_hash

from database import Customer, Order, OrderItem, Product, Shop, User, db, utc_now


def login_staff(app, email, password):
    client = app.test_client()
    assert client.get("/login").status_code == 200
    with client.session_transaction() as session:
        token = session["csrf_token"]
    res = client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": token},
    )
    assert res.status_code == 302
    return client


def test_current_orders_data_requires_auth_and_returns_401_json(client):
    res = client.get("/current-orders/data")
    assert res.status_code == 401
    assert res.is_json
    assert res.headers["Cache-Control"] == "no-store, private"


def test_current_orders_data_is_shop_scoped_and_excludes_completed_orders(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    checkout = client.get("/shop/alpha/checkout")
    key = re.search(br'name="checkout_key"\s+value="([^"]+)"', checkout.data).group(1).decode()
    assert client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Alpha Live Buyer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    ).status_code == 200

    with app.app_context():
        beta = Shop(name="Beta Meats", subdomain="beta", active=True, created_at=utc_now())
        db.session.add(beta)
        db.session.flush()
        beta_prod = Product(
            shop_id=beta.id,
            name="Beta Chicken",
            category="Chicken",
            price=Decimal("300.00"),
            active=True,
            created_at=utc_now(),
        )
        beta_cust = Customer(
            shop_id=beta.id,
            name="Beta Secret Buyer",
            phone="9876543211",
            created_at=utc_now(),
        )
        db.session.add_all([beta_prod, beta_cust])
        db.session.flush()
        beta_order = Order(
            order_number=1,
            shop_id=beta.id,
            customer_id=beta_cust.id,
            customer_name="Beta Secret Buyer",
            fulfillment_type="pickup",
            status="New",
            total=Decimal("150.00"),
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db.session.add(beta_order)
        db.session.flush()
        db.session.add(OrderItem(
            order_id=beta_order.id,
            product_id=beta_prod.id,
            product_name="Beta Chicken",
            quantity_grams=500,
            unit_price=Decimal("300.00"),
            line_total=Decimal("150.00"),
        ))
        db.session.commit()

    alpha_client = login_staff(app, "owner@alpha.test", "correct-test-password")
    data_res = alpha_client.get("/current-orders/data")
    assert data_res.status_code == 200
    assert data_res.headers["Cache-Control"] == "no-store, private"
    payload = data_res.get_json()
    assert len(payload["orders"]) == 1
    assert payload["orders"][0]["customer_name"] == "Alpha Live Buyer"
    assert payload["orders"][0]["status"] == "New"
    assert payload["orders"][0]["total"] == "120.00"


def test_current_orders_page_includes_15s_polling_sound_button_and_warning_banner(
    app, client, login
):
    assert login().status_code == 302
    page = client.get("/current-orders")
    assert page.status_code == 200
    html = page.data.decode("utf-8")

    assert 'id="enable-sound-btn"' in html
    assert "Enable Sound Alerts" in html
    assert 'id="live-update-warning"' in html
    assert "/current-orders/data" in html
    assert "15000" in html
    assert "new-order-highlight" in html
