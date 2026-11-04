from datetime import datetime
from decimal import Decimal

from sqlalchemy.exc import SQLAlchemyError

from database import Customer, Order, Product, Shop, db


def place_order(
    client,
    csrf_token,
    subdomain="alpha",
    name="Test Customer",
    phone="9876543210"
):
    return client.post(
        f"/shop/{subdomain}/place-order",
        data={"name": name, "phone": phone, "csrf_token": csrf_token}
    )


def test_normal_checkout_creates_order_and_clears_cart(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)

    response = place_order(client, public_csrf_token)

    assert response.status_code == 200
    with client.session_transaction() as session:
        assert "cart" not in session
    with app.app_context():
        order = Order.query.one()
        assert order.shop_id == shop_id
        assert order.order_number == 1
        assert order.total == Decimal("120.00")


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

    def fail_order_number_allocation(_shop_id):
        raise SQLAlchemyError("test transaction failure")

    monkeypatch.setattr(
        "web_app.get_next_order_number",
        fail_order_number_allocation
    )

    response = place_order(client, public_csrf_token)

    assert response.status_code == 500
    with client.session_transaction() as session:
        assert session["cart"] == [{
            "shop_id": shop_id,
            "product_id": product_id,
            "quantity": 500
        }]
    with app.app_context():
        assert Order.query.count() == 0
        assert Customer.query.count() == 0


def test_advisory_lock_helper_is_a_sqlite_no_op(app):
    from database import acquire_shop_checkout_lock

    with app.app_context():
        with db.session.begin():
            assert acquire_shop_checkout_lock(1) is None
