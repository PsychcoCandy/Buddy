"""Tests for owner-only product management and order item product_name snapshots."""

from datetime import datetime
from decimal import Decimal
import re

from werkzeug.security import generate_password_hash

from database import Order, OrderItem, Product, Shop, User, db


def login_user(app, email, password):
    client = app.test_client()
    login_page = client.get("/login")
    assert login_page.status_code == 200
    with client.session_transaction() as session:
        token = session["csrf_token"]
    res = client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": token},
    )
    assert res.status_code == 302
    assert client.get("/dashboard").status_code == 200
    with client.session_transaction() as session:
        return client, session["csrf_token"]


def checkout_key_for_alpha(client):
    res = client.get("/shop/alpha/checkout")
    assert res.status_code == 200
    return re.search(br'name="checkout_key"\s+value="([^"]+)"', res.data).group(1).decode()


def test_product_management_requires_owner_role(app, client, shop_ids):
    shop_id, product_id = shop_ids
    with app.app_context():
        db.session.add(User(
            shop_id=shop_id,
            name="Alpha Staff",
            email="staff@alpha.test",
            password_hash=generate_password_hash("staff-test-password"),
            role="staff",
            active=True,
            created_at=datetime.now(),
        ))
        db.session.commit()

    # Unauthenticated requests redirect to login.
    assert client.get("/products").status_code == 302
    assert client.get("/products/new").status_code == 302

    # Non-owner staff gets 403 Forbidden and sees no Products link.
    staff_client, staff_csrf = login_user(app, "staff@alpha.test", "staff-test-password")
    dashboard = staff_client.get("/dashboard")
    assert b"/products" not in dashboard.data

    assert staff_client.get("/products").status_code == 403
    assert staff_client.get("/products/new").status_code == 403
    assert staff_client.get(f"/products/{product_id}/edit").status_code == 403
    assert staff_client.post(
        "/products/new",
        data={"name": "Mutton", "category": "Mutton", "price": "600", "csrf_token": staff_csrf},
    ).status_code == 403
    assert staff_client.post(
        f"/products/{product_id}/edit",
        data={"name": "Renamed", "price": "250", "csrf_token": staff_csrf},
    ).status_code == 403
    assert staff_client.post(
        f"/products/{product_id}/stock",
        data={"stock_action": "out_of_stock", "csrf_token": staff_csrf},
    ).status_code == 403


def test_owner_cannot_manage_another_shops_product(app, shop_ids):
    with app.app_context():
        beta = Shop(name="Beta Meats", subdomain="beta", active=True, created_at=datetime.now())
        db.session.add(beta)
        db.session.flush()
        beta_product = Product(
            shop_id=beta.id,
            name="Beta Mutton",
            category="Mutton",
            price=Decimal("700.00"),
            active=True,
            created_at=datetime.now(),
        )
        db.session.add(beta_product)
        db.session.commit()
        beta_product_id = beta_product.id

    owner_client, owner_csrf = login_user(app, "owner@alpha.test", "correct-test-password")
    assert owner_client.get(f"/products/{beta_product_id}/edit").status_code == 404
    assert owner_client.post(
        f"/products/{beta_product_id}/edit",
        data={"name": "Hacked", "price": "1.00", "csrf_token": owner_csrf},
    ).status_code == 404
    assert owner_client.post(
        f"/products/{beta_product_id}/stock",
        data={"stock_action": "out_of_stock", "csrf_token": owner_csrf},
    ).status_code == 404

    with app.app_context():
        unchanged = db.session.get(Product, beta_product_id)
        assert unchanged.name == "Beta Mutton"
        assert unchanged.price == Decimal("700.00")
        assert unchanged.active is True


def test_owner_can_add_edit_and_toggle_stock_without_hard_delete(app, client, shop_ids):
    owner_client, owner_csrf = login_user(app, "owner@alpha.test", "correct-test-password")

    # Add product
    add_res = owner_client.post(
        "/products/new",
        data={
            "name": "Mutton Curry Cut",
            "category": "Mutton",
            "price": "680.50",
            "active": "1",
            "csrf_token": owner_csrf,
        },
    )
    assert add_res.status_code == 302

    # Duplicate name in same shop is rejected
    dup_res = owner_client.post(
        "/products/new",
        data={
            "name": "mutton curry cut",
            "category": "Mutton",
            "price": "700.00",
            "active": "1",
            "csrf_token": owner_csrf,
        },
    )
    assert dup_res.status_code == 400
    assert b"already exists" in dup_res.data

    with app.app_context():
        mutton = Product.query.filter_by(name="Mutton Curry Cut").one()
        mutton_id = mutton.id
        assert mutton.price == Decimal("680.50")
        assert mutton.active is True

    # Appears on customer menu
    assert b"Mutton Curry Cut" in client.get("/shop/alpha/menu").data

    # Mark out of stock via active flag
    out_res = owner_client.post(
        f"/products/{mutton_id}/stock",
        data={"stock_action": "out_of_stock", "csrf_token": owner_csrf},
    )
    assert out_res.status_code == 302

    with app.app_context():
        # Never hard-deleted; still present with active=False
        mutton = db.session.get(Product, mutton_id)
        assert mutton is not None
        assert mutton.active is False

    # Hidden from customer menu, visible as Out of Stock on owner page
    assert b"Mutton Curry Cut" not in client.get("/shop/alpha/menu").data
    products_html = owner_client.get("/products").data
    assert b"Mutton Curry Cut" in products_html
    assert b"Out of Stock" in products_html

    # Mark back in stock and edit name & price
    in_res = owner_client.post(
        f"/products/{mutton_id}/stock",
        data={"stock_action": "in_stock", "csrf_token": owner_csrf},
    )
    assert in_res.status_code == 302

    edit_res = owner_client.post(
        f"/products/{mutton_id}/edit",
        data={
            "name": "Premium Mutton Cut",
            "price": "720.00",
            "active": "1",
            "csrf_token": owner_csrf,
        },
    )
    assert edit_res.status_code == 302

    with app.app_context():
        updated = db.session.get(Product, mutton_id)
        assert updated.name == "Premium Mutton Cut"
        assert updated.price == Decimal("720.00")
        assert updated.active is True

    assert b"Premium Mutton Cut" in client.get("/shop/alpha/menu").data


def test_renaming_product_does_not_alter_past_orders_or_best_sellers(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id, quantity=500)
    key = checkout_key_for_alpha(client)

    order_res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Snapshot Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert order_res.status_code == 200
    assert b"Test Chicken" in order_res.data

    owner_client, owner_csrf = login_user(app, "owner@alpha.test", "correct-test-password")

    # Confirm the order so it appears in Dashboard Best Sellers too.
    owner_client.post(
        "/update-status",
        data={"order_number": "1", "status": "Confirmed", "csrf_token": owner_csrf},
    )

    # Rename product and change its price.
    edit_res = owner_client.post(
        f"/products/{product_id}/edit",
        data={
            "name": "Renamed Chicken Deluxe",
            "price": "320.00",
            "active": "1",
            "csrf_token": owner_csrf,
        },
    )
    assert edit_res.status_code == 302

    with app.app_context():
        item = OrderItem.query.one()
        assert item.product_name == "Test Chicken"
        assert item.unit_price == Decimal("240.00")

    # Resubmitted confirmation page still shows the historical product name.
    retry_res = client.post(
        "/shop/alpha/place-order",
        data={"checkout_key": key, "csrf_token": public_csrf_token},
    )
    assert retry_res.status_code == 200
    assert b"Test Chicken" in retry_res.data
    assert b"Renamed Chicken Deluxe" not in retry_res.data

    # Every staff order view and Dashboard Best Sellers still shows "Test Chicken".
    for path in ("/dashboard", "/orders", "/current-orders", "/order/1"):
        page = owner_client.get(path)
        assert page.status_code == 200
        assert b"Test Chicken" in page.data
        assert b"Renamed Chicken Deluxe" not in page.data
