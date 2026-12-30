"""Tests for checkout price-change detection, preserved inputs, and completed retries."""

from decimal import Decimal
import re

from database import CheckoutContext, Order, Product, db


def checkout_tokens(client):
    response = client.get("/shop/alpha/checkout")
    assert response.status_code == 200
    key = re.search(br'name="checkout_key"\s+value="([^"]+)"', response.data).group(1).decode()
    fp = re.search(
        br'name="quoted_price_fingerprint"\s+value="([^"]+)"',
        response.data,
    ).group(1).decode()
    return key, fp, response


def test_price_increase_rejects_first_submit_preserves_details_and_accepts_second_submit(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id, quantity=500)
    key, fp, initial_page = checkout_tokens(client)
    assert b"120.00" in initial_page.data

    with app.app_context():
        db.session.get(Product, product_id).price = Decimal("300.00")
        db.session.commit()

    first_submit = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Alice Buyer",
            "phone": "9876543210",
            "fulfillment_type": "delivery",
            "delivery_address": "123 Market Lane, Block B",
            "checkout_key": key,
            "quoted_price_fingerprint": fp,
            "csrf_token": public_csrf_token,
        },
    )

    assert first_submit.status_code == 200
    assert b"Prices have changed since you opened checkout." in first_submit.data
    assert b"150.00" in first_submit.data
    assert b"240.00" in first_submit.data
    assert b"300.00" in first_submit.data
    assert b"Alice Buyer" in first_submit.data
    assert b"9876543210" in first_submit.data
    assert b"123 Market Lane, Block B" in first_submit.data
    assert b'value="delivery"' in first_submit.data
    assert b"checked" in first_submit.data

    with app.app_context():
        assert Order.query.count() == 0
        assert CheckoutContext.query.filter_by(checkout_key=key).one().status == "active"

    new_fp = re.search(
        br'name="quoted_price_fingerprint"\s+value="([^"]+)"',
        first_submit.data,
    ).group(1).decode()
    assert new_fp != fp

    second_submit = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Alice Buyer",
            "phone": "9876543210",
            "fulfillment_type": "delivery",
            "delivery_address": "123 Market Lane, Block B",
            "checkout_key": key,
            "quoted_price_fingerprint": new_fp,
            "csrf_token": public_csrf_token,
        },
    )
    assert second_submit.status_code == 200
    assert b"Order Confirmed!" in second_submit.data

    with app.app_context():
        order = Order.query.one()
        assert order.total == Decimal("150.00")


def test_price_decrease_and_second_price_change_still_require_review(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id, quantity=1000)
    key, _fp, _ = checkout_tokens(client)

    with app.app_context():
        db.session.get(Product, product_id).price = Decimal("200.00")
        db.session.commit()

    # Even without quoted_price_fingerprint in form, CheckoutContext catches it.
    first_submit = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Bob Buyer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert first_submit.status_code == 200
    assert b"Prices have changed" in first_submit.data
    assert b"200.00" in first_submit.data
    with app.app_context():
        assert Order.query.count() == 0

    # Price changes again before the second submit -> still blocked once more.
    with app.app_context():
        db.session.get(Product, product_id).price = Decimal("210.00")
        db.session.commit()

    second_submit = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Bob Buyer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert second_submit.status_code == 200
    assert b"Prices have changed" in second_submit.data
    assert b"210.00" in second_submit.data
    with app.app_context():
        assert Order.query.count() == 0

    # Final submit with stable price places the order.
    third_submit = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Bob Buyer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert third_submit.status_code == 200
    with app.app_context():
        assert Order.query.one().total == Decimal("210.00")


def test_stale_checkout_tab_catches_price_change_even_after_other_tab_reloads(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id, quantity=500)
    key, old_fp, _ = checkout_tokens(client)

    with app.app_context():
        db.session.get(Product, product_id).price = Decimal("360.00")
        db.session.commit()

    # Another tab reloads GET /checkout and updates CheckoutContext to 360.00.
    reloaded_key, new_fp, _ = checkout_tokens(client)
    assert reloaded_key == key
    assert new_fp != old_fp

    # Submitting the stale tab with old_fp must still block and show 180.00.
    stale_submit = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Tab User",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "quoted_price_fingerprint": old_fp,
            "csrf_token": public_csrf_token,
        },
    )
    assert stale_submit.status_code == 200
    assert b"Prices have changed" in stale_submit.data
    assert b"180.00" in stale_submit.data
    with app.app_context():
        assert Order.query.count() == 0


def test_resubmitting_completed_order_after_price_change_returns_same_order(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id, quantity=500)
    key, fp, _ = checkout_tokens(client)

    first = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Done Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "quoted_price_fingerprint": fp,
            "csrf_token": public_csrf_token,
        },
    )
    assert first.status_code == 200
    assert b"Order Confirmed!" in first.data

    with app.app_context():
        db.session.get(Product, product_id).price = Decimal("500.00")
        db.session.commit()

    retry = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Done Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "quoted_price_fingerprint": fp,
            "csrf_token": public_csrf_token,
        },
    )
    assert retry.status_code == 200
    assert b"Order Confirmed!" in retry.data
    assert b"120.00" in retry.data
    assert b"Prices have changed" not in retry.data
    with app.app_context():
        orders = Order.query.all()
        assert len(orders) == 1
        assert orders[0].total == Decimal("120.00")
