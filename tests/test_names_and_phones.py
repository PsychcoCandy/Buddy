"""Tests for multilingual customer names and prefixed phone number normalization."""

import re

import pytest

from database import Customer, Order
import web_app


def checkout_key_for_alpha(client):
    response = client.get("/shop/alpha/checkout")
    assert response.status_code == 200
    return re.search(br'name="checkout_key"\s+value="([^"]+)"', response.data).group(1).decode()


@pytest.mark.parametrize(
    "valid_name",
    [
        "Ravi Kumar",
        "रवि कुमार",
        "தமிழ் செல்வன்",
        "A. P. J. Abdul-Kalam",
        "O'Connor-Smith",
        "Mary’s Kitchen",
        "A" * 100,
    ],
)
def test_multilingual_and_punctuated_names_are_accepted(
    app, client, set_cart, shop_ids, public_csrf_token, valid_name
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key = checkout_key_for_alpha(client)

    res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": f"  {valid_name}  ",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )

    assert res.status_code == 200
    with app.app_context():
        order = Order.query.one()
        assert order.customer_name == valid_name


@pytest.mark.parametrize(
    "invalid_name",
    [
        "",
        "   ",
        "...",
        "---",
        "'''",
        ". - '",
        "Ravi123",
        "Ravi@home",
        "\u093eरवि",
        "A" * 101,
    ],
)
def test_invalid_names_without_letter_or_over_limit_are_rejected(
    app, client, set_cart, shop_ids, public_csrf_token, invalid_name
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key = checkout_key_for_alpha(client)

    res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": invalid_name,
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )

    assert res.status_code == 400
    assert b"Invalid name." in res.data
    with app.app_context():
        assert Order.query.count() == 0


@pytest.mark.parametrize(
    ("submitted_phone", "expected_stored"),
    [
        ("+919876543210", "9876543210"),
        ("+91 98765 43210", "9876543210"),
        ("+91-98765-43210", "9876543210"),
        ("919876543210", "9876543210"),
        ("91 9876543210", "9876543210"),
        ("09876543210", "9876543210"),
        ("0 98765-43210", "9876543210"),
        ("9198765432", "9198765432"),
    ],
)
def test_phone_prefixes_are_accepted_and_stored_as_10_digits(
    app, client, set_cart, shop_ids, public_csrf_token, submitted_phone, expected_stored
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key = checkout_key_for_alpha(client)

    res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Phone Tester",
            "phone": submitted_phone,
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )

    assert res.status_code == 200
    with app.app_context():
        customer = Customer.query.one()
        assert customer.phone == expected_stored


@pytest.mark.parametrize(
    "invalid_phone",
    [
        "+44 9876543210",
        "+91 09876543210",
        "+91 987654321",
        "009876543210",
        "98765+43210",
        "98765abc210",
        "12345",
    ],
)
def test_invalid_phone_prefixes_are_rejected(
    app, client, set_cart, shop_ids, public_csrf_token, invalid_phone
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key = checkout_key_for_alpha(client)

    res = client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Phone Tester",
            "phone": invalid_phone,
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )

    assert res.status_code == 400
    assert b"Invalid phone number." in res.data
    with app.app_context():
        assert Order.query.count() == 0


def test_phone_rate_limit_normalizes_prefix_variants_to_same_bucket(
    client, set_cart, shop_ids, public_csrf_token, monkeypatch
):
    now = [3000.0]
    monkeypatch.setattr(web_app.rate_limiter, "_clock", lambda: now[0])
    shop_id, product_id = shop_ids

    variants = [
        "9876543210",
        "+91 9876543210",
        "919876543210",
        "09876543210",
        "+91-98765-43210",
    ]
    for idx, phone_value in enumerate(variants):
        set_cart(shop_id, product_id)
        key = checkout_key_for_alpha(client)
        res = client.post(
            "/shop/alpha/place-order",
            environ_base={"REMOTE_ADDR": f"198.51.100.{50 + idx}"},
            data={
                "name": "Prefix Limiter",
                "phone": phone_value,
                "fulfillment_type": "pickup",
                "checkout_key": key,
                "csrf_token": public_csrf_token,
            },
        )
        assert res.status_code == 200

    set_cart(shop_id, product_id)
    key = checkout_key_for_alpha(client)
    blocked = client.post(
        "/shop/alpha/place-order",
        environ_base={"REMOTE_ADDR": "198.51.100.99"},
        data={
            "name": "Prefix Limiter",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert blocked.status_code == 429
