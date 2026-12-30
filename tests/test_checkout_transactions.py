from datetime import datetime
from decimal import Decimal
import re

from sqlalchemy.exc import SQLAlchemyError

from database import Customer, Order, Product, Shop, ShoppingCart, ShoppingCartItem, CheckoutContext, db


def place_order(
    client,
    csrf_token,
    subdomain="alpha",
    name="Test Customer",
    phone="9876543210",
    checkout_key=None,
    fulfillment_type="pickup",
    delivery_address=None
):
    if checkout_key is None:
        checkout_key = prepare_checkout(client, subdomain)

    data = {
        "name": name,
        "phone": phone,
        "fulfillment_type": fulfillment_type,
        "csrf_token": csrf_token,
        "checkout_key": checkout_key
    }
    if delivery_address is not None:
        data["delivery_address"] = delivery_address

    return client.post(
        f"/shop/{subdomain}/place-order",
        data=data
    )


def prepare_checkout(client, subdomain="alpha"):
    response = client.get(f"/shop/{subdomain}/checkout")
    assert response.status_code == 200
    match = re.search(br'name="checkout_key"\s+value="([^"]+)"', response.data)
    assert match is not None
    return match.group(1).decode()


def test_normal_checkout_creates_order_and_clears_cart(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)

    response = place_order(client, public_csrf_token)

    assert response.status_code == 200
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    with app.app_context():
        # The browser retains only the opaque cart identifier after checkout.
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).count() == 0
        order = Order.query.one()
        assert order.shop_id == shop_id
        assert order.order_number == 1
        assert order.total == Decimal("120.00")
        assert order.checkout_key


def test_checkout_key_is_stable_and_successful_retry_returns_existing_order(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    checkout_key = prepare_checkout(client)

    assert prepare_checkout(client) == checkout_key
    first = place_order(client, public_csrf_token, checkout_key=checkout_key)
    retry = place_order(client, public_csrf_token, checkout_key=checkout_key)

    assert first.status_code == 200
    assert retry.status_code == 200
    with app.app_context():
        orders = Order.query.all()
        assert len(orders) == 1
        assert orders[0].shop_id == shop_id
        assert orders[0].checkout_key == checkout_key


def test_missing_or_mismatched_checkout_key_is_rejected(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    checkout_key = prepare_checkout(client)

    missing = client.post(
        "/shop/alpha/place-order",
        data={"name": "Test Customer", "phone": "9876543210", "csrf_token": public_csrf_token}
    )
    mismatched = place_order(
        client,
        public_csrf_token,
        checkout_key=f"{checkout_key}different"
    )

    assert missing.status_code == 400
    assert b"Invalid checkout." in missing.data
    assert mismatched.status_code == 400
    assert b"Invalid checkout." in mismatched.data
    with app.app_context():
        assert Order.query.count() == 0


def test_cart_mutation_invalidates_the_previous_checkout_key(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    old_key = prepare_checkout(client)
    updated = client.post(
        "/shop/alpha/update-cart",
        data={
            "product_id": product_id,
            "quantity": "1000",
            "cart_revision": "0",
            "csrf_token": public_csrf_token
        }
    )
    old_key_submission = place_order(
        client,
        public_csrf_token,
        checkout_key=old_key
    )
    new_key = prepare_checkout(client)

    assert updated.status_code == 302
    assert old_key_submission.status_code == 409
    assert new_key != old_key
    assert place_order(client, public_csrf_token, checkout_key=new_key).status_code == 200
    with app.app_context():
        assert Order.query.count() == 1
        assert Order.query.one().shop_id == shop_id


def test_checkout_key_cannot_be_reused_for_another_shop(
    app, client, set_cart, shop_ids, public_csrf_token
):
    alpha_shop_id, alpha_product_id = shop_ids
    set_cart(alpha_shop_id, alpha_product_id)
    alpha_key = prepare_checkout(client)

    with app.app_context():
        beta_shop = Shop(
            name="Beta Meats",
            subdomain="beta",
            active=True,
            created_at=datetime.now()
        )
        db.session.add(beta_shop)
        db.session.flush()
        beta_product = Product(
            shop_id=beta_shop.id,
            name="Beta Chicken",
            category="Chicken",
            price=Decimal("300.00"),
            active=True,
            created_at=datetime.now()
        )
        db.session.add(beta_product)
        db.session.commit()
        beta_shop_id = beta_shop.id
        beta_product_id = beta_product.id

    set_cart(beta_shop_id, beta_product_id)
    response = place_order(
        client,
        public_csrf_token,
        subdomain="beta",
        checkout_key=alpha_key
    )

    assert response.status_code == 400
    assert b"Invalid checkout." in response.data
    with app.app_context():
        assert Order.query.count() == 0


def test_order_numbers_increment_within_one_shop(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids

    set_cart(shop_id, product_id)
    assert place_order(client, public_csrf_token, phone="9876543210").status_code == 200
    set_cart(shop_id, product_id)
    assert place_order(client, public_csrf_token, phone="9876543211").status_code == 200

    with app.app_context():
        order_numbers = [
            order.order_number
            for order in Order.query.order_by(Order.order_number).all()
        ]
    assert order_numbers == [1, 2]


def test_order_numbers_are_independent_per_shop(
    app, client, set_cart, shop_ids, public_csrf_token
):
    first_shop_id, first_product_id = shop_ids
    with app.app_context():
        second_shop = Shop(
            name="Beta Meats",
            subdomain="beta",
            active=True,
            created_at=datetime.now()
        )
        db.session.add(second_shop)
        db.session.flush()
        second_product = Product(
            shop_id=second_shop.id,
            name="Beta Chicken",
            category="Chicken",
            price=Decimal("300.00"),
            active=True,
            created_at=datetime.now()
        )
        db.session.add(second_product)
        db.session.commit()
        second_shop_id = second_shop.id
        second_product_id = second_product.id

    set_cart(first_shop_id, first_product_id)
    assert place_order(client, public_csrf_token, "alpha", phone="9876543210").status_code == 200
    set_cart(second_shop_id, second_product_id)
    assert place_order(client, public_csrf_token, "beta", phone="9876543211").status_code == 200

    with app.app_context():
        first_order = Order.query.filter_by(shop_id=first_shop_id).one()
        second_order = Order.query.filter_by(shop_id=second_shop_id).one()
        assert first_order.order_number == 1
        assert second_order.order_number == 1


def test_checkout_reuses_customer_for_the_same_shop_and_phone(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids

    set_cart(shop_id, product_id)
    assert place_order(client, public_csrf_token, name="First Name").status_code == 200
    set_cart(shop_id, product_id)
    assert place_order(client, public_csrf_token, name="Updated Name").status_code == 200

    with app.app_context():
        customer = Customer.query.filter_by(
            shop_id=shop_id,
            phone="9876543210"
        ).one()
        orders = Order.query.order_by(Order.order_number).all()
        assert customer.name == "Updated Name"
        assert len(orders) == 2
        assert {order.customer_id for order in orders} == {customer.id}


def test_failed_checkout_rolls_back_and_preserves_cart(
    app, client, monkeypatch, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    checkout_key = prepare_checkout(client)
    from web_app import get_next_order_number

    def fail_order_number_allocation(_shop_id):
        raise SQLAlchemyError("test transaction failure")

    monkeypatch.setattr(
        "web_app.get_next_order_number",
        fail_order_number_allocation
    )

    response = place_order(client, public_csrf_token, checkout_key=checkout_key)

    assert response.status_code == 500
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    with app.app_context():
        assert Order.query.count() == 0
        assert Customer.query.count() == 0
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).one().quantity_grams == 500
        assert CheckoutContext.query.filter_by(checkout_key=checkout_key).one().status == "active"

    monkeypatch.setattr("web_app.get_next_order_number", get_next_order_number)
    retry = place_order(client, public_csrf_token, checkout_key=checkout_key)

    assert retry.status_code == 200
    with app.app_context():
        assert Order.query.count() == 1


def test_advisory_lock_helper_is_a_sqlite_no_op(app):
    from database import acquire_shop_checkout_lock

    with app.app_context():
        with db.session.begin():
            assert acquire_shop_checkout_lock(1) is None
