from datetime import datetime
from decimal import Decimal
import re

import pytest

from database import Order, Product, Shop, ShoppingCart, ShoppingCartItem, CheckoutContext, db
from web_app import app as buddy_app


def public_post(client, path, token, data=None, base_url=None):
    form_data = {"csrf_token": token}
    if data:
        form_data.update(data)
    if (
        any(segment in path for segment in ("add-to-cart", "update-cart", "remove-from-cart"))
        and "cart_revision" not in form_data
    ):
        with client.session_transaction() as session:
            cart_id = session.get("cart_id")
        if cart_id:
            with buddy_app.app_context():
                cart = db.session.get(ShoppingCart, cart_id)
                form_data["cart_revision"] = str(cart.revision if cart else 0)
        else:
            form_data["cart_revision"] = "0"
    return client.post(path, data=form_data, base_url=base_url)


def add_second_shop(app):
    with app.app_context():
        shop = Shop(
            name="Beta Meats",
            subdomain="beta",
            active=True,
            created_at=datetime.now()
        )
        db.session.add(shop)
        db.session.flush()
        product = Product(
            shop_id=shop.id,
            name="Beta Chicken",
            category="Chicken",
            price=Decimal("300.00"),
            active=True,
            created_at=datetime.now()
        )
        db.session.add(product)
        db.session.commit()
        return shop.id, product.id


@pytest.mark.parametrize(
    ("path", "data", "base_url"),
    [
        ("/shop/alpha/add-to-cart", {"product_id": "1", "quantity": "500"}, None),
        ("/add-to-cart", {"product_id": "1", "quantity": "500"}, "https://alpha.example.test"),
        ("/shop/alpha/update-cart", {"product_id": "1", "quantity": "500"}, None),
        ("/update-cart", {"product_id": "1", "quantity": "500"}, "https://alpha.example.test"),
        ("/shop/alpha/remove-from-cart", {"product_id": "1"}, None),
        ("/remove-from-cart", {"product_id": "1"}, "https://alpha.example.test"),
        ("/shop/alpha/place-order", {"name": "Test Customer", "phone": "9876543210"}, None),
        ("/place-order", {"name": "Test Customer", "phone": "9876543210"}, "https://alpha.example.test"),
    ]
)
def test_public_state_changing_routes_reject_missing_or_invalid_csrf(
    client, path, data, base_url
):
    missing = client.post(path, data=data, base_url=base_url)
    invalid = client.post(
        path,
        data={**data, "csrf_token": "invalid"},
        base_url=base_url
    )

    assert missing.status_code == 400
    assert invalid.status_code == 400
    assert b"refresh and try again" in missing.data.lower()
    assert b"refresh and try again" in invalid.data.lower()


def test_public_cart_mutations_accept_valid_csrf_and_ignore_client_price(
    app, client, public_csrf_token, shop_ids
):
    shop_id, product_id = shop_ids

    added = public_post(
        client,
        "/shop/alpha/add-to-cart",
        public_csrf_token,
        {
            "product_id": str(product_id),
            "quantity": "500",
            "price": "0.01",
            "total": "0.01"
        }
    )
    assert added.status_code == 302
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
        assert "cart" not in session
    with app.app_context():
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).one().quantity_grams == 500

    updated = public_post(
        client,
        "/shop/alpha/update-cart",
        public_csrf_token,
        {"product_id": str(product_id), "quantity": "1000", "price": "0.01"}
    )
    assert updated.status_code == 302

    with app.app_context():
        product = db.session.get(Product, product_id)
        assert product.price == Decimal("240.00")

    removed = public_post(
        client,
        "/shop/alpha/remove-from-cart",
        public_csrf_token,
        {"product_id": str(product_id), "total": "0.01"}
    )
    assert removed.status_code == 302
    with app.app_context():
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).count() == 0


def test_host_based_storefront_form_uses_a_valid_public_csrf_token(
    client, shop_ids
):
    _, product_id = shop_ids
    menu = client.get("/menu", base_url="https://alpha.example.test")
    token_match = re.search(
        br'name="csrf_token"\s+value="([^"]+)"',
        menu.data
    )

    assert menu.status_code == 200
    assert token_match is not None
    bootstrap = client.post(
        "/cart-bootstrap", base_url="https://alpha.example.test",
        data={"csrf_token": token_match.group(1).decode()}
    )
    assert bootstrap.status_code == 200
    revision_match = re.search(br'name="cart_revision" value="([^"]+)"', menu.data)
    response = client.post(
        "/add-to-cart",
        base_url="https://alpha.example.test",
        data={
            "csrf_token": token_match.group(1).decode(),
            "product_id": str(product_id),
            "quantity": "500",
            "cart_revision": revision_match.group(1).decode()
        }
    )
    assert response.status_code == 302


@pytest.mark.parametrize("quantity", ["0", "-1", "1.5", "abc", "100001"])
def test_invalid_or_excessive_quantities_are_rejected(
    client, public_csrf_token, shop_ids, quantity
):
    _, product_id = shop_ids
    response = public_post(
        client,
        "/shop/alpha/add-to-cart",
        public_csrf_token,
        {"product_id": str(product_id), "quantity": quantity}
    )

    assert response.status_code == 400
    assert b"Invalid quantity." in response.data


@pytest.mark.parametrize("quantity", ["0", "-1", "1.5", "abc", "100001"])
def test_invalid_or_excessive_cart_updates_are_rejected(
    client, public_csrf_token, set_cart, shop_ids, quantity
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)

    response = public_post(
        client,
        "/shop/alpha/update-cart",
        public_csrf_token,
        {"product_id": str(product_id), "quantity": quantity}
    )

    assert response.status_code == 400
    assert b"Invalid quantity." in response.data
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    with buddy_app.app_context():
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).one().quantity_grams == 500


@pytest.mark.parametrize("product_id", ["0", "-1", "1.5", "abc", "999999"])
def test_invalid_or_unavailable_product_ids_are_rejected(
    client, public_csrf_token, product_id
):
    response = public_post(
        client,
        "/shop/alpha/add-to-cart",
        public_csrf_token,
        {"product_id": product_id, "quantity": "500"}
    )

    expected_status = 404 if product_id == "999999" else 400
    assert response.status_code == expected_status


def test_inactive_product_cannot_be_added_or_updated(
    app, client, public_csrf_token, set_cart, shop_ids
):
    shop_id, product_id = shop_ids
    with app.app_context():
        db.session.get(Product, product_id).active = False
        db.session.commit()

    added = public_post(
        client,
        "/shop/alpha/add-to-cart",
        public_csrf_token,
        {"product_id": str(product_id), "quantity": "500"}
    )
    assert added.status_code == 404

    set_cart(shop_id, product_id)
    updated = public_post(
        client,
        "/shop/alpha/update-cart",
        public_csrf_token,
        {"product_id": str(product_id), "quantity": "500"}
    )
    assert updated.status_code == 404


def test_cross_shop_cart_cannot_be_viewed_mutated_or_checked_out(
    app, client, public_csrf_token, set_cart, shop_ids
):
    alpha_shop_id, alpha_product_id = shop_ids
    beta_shop_id, beta_product_id = add_second_shop(app)
    set_cart(alpha_shop_id, alpha_product_id)

    # Visiting Shop Beta sees Beta's empty cart, never Alpha's items.
    cart = client.get("/shop/beta/cart")
    assert cart.status_code == 200
    assert b"Test Chicken" not in cart.data
    assert b"Your cart is empty." in cart.data

    # Adding to Beta creates a separate cart for Beta without touching Alpha's cart.
    add = public_post(
        client,
        "/shop/beta/add-to-cart",
        public_csrf_token,
        {"product_id": str(beta_product_id), "quantity": "500", "cart_revision": "0"},
    )
    assert add.status_code == 302

    # Placing a Beta order without a Beta checkout key still fails and creates 0 Beta orders.
    checkout = public_post(
        client,
        "/shop/beta/place-order",
        public_csrf_token,
        {"name": "Test Customer", "phone": "9876543210", "fulfillment_type": "pickup"},
    )
    assert checkout.status_code == 400

    alpha_cart = client.get("/shop/alpha/cart")
    assert alpha_cart.status_code == 200
    assert b"Test Chicken" in alpha_cart.data
    assert b"Beta Chicken" not in alpha_cart.data
    with app.app_context():
        assert Order.query.filter_by(shop_id=beta_shop_id).count() == 0


@pytest.mark.parametrize(
    ("name", "phone", "message"),
    [
        ("", "9876543210", b"Invalid name."),
        ("A" * 101, "9876543210", b"Invalid name."),
        ("Customer123", "9876543210", b"Invalid name."),
        ("Test Customer", "98765abc210", b"Invalid phone number."),
        ("Test Customer", "987654321", b"Invalid phone number."),
    ]
)
def test_invalid_customer_details_preserve_cart(
    app, client, public_csrf_token, set_cart, shop_ids, name, phone, message
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    checkout_page = client.get("/shop/alpha/checkout")
    assert checkout_page.status_code == 200
    key_match = re.search(br'name="checkout_key"\s+value="([^"]+)"', checkout_page.data)
    assert key_match is not None
    checkout_key = key_match.group(1).decode()

    response = public_post(
        client,
        "/shop/alpha/place-order",
        public_csrf_token,
        {"name": name, "phone": phone, "checkout_key": checkout_key}
    )

    assert response.status_code == 400
    assert message in response.data
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    with app.app_context():
        assert Order.query.count() == 0
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).one().quantity_grams == 500
