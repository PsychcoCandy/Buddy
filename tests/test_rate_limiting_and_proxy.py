"""Tests for reverse-proxy client IP detection and rate limiting."""

import re

import web_app
from database import Order


def login_csrf(client):
    response = client.get("/login")
    assert response.status_code == 200
    with client.session_transaction() as session:
        return session["csrf_token"]


def prepare_checkout_key(client):
    response = client.get("/shop/alpha/checkout")
    assert response.status_code == 200
    match = re.search(br'name="checkout_key"\s+value="([^"]+)"', response.data)
    assert match is not None
    return match.group(1).decode()


def test_client_ip_ignores_x_forwarded_for_by_default(app, client):
    assert app.config["TRUSTED_PROXY_COUNT"] == 0
    with app.test_request_context(
        "/login",
        environ_base={"REMOTE_ADDR": "198.51.100.10"},
        headers={"X-Forwarded-For": "203.0.113.50"},
    ):
        assert web_app.get_client_ip() == "198.51.100.10"


def test_client_ip_extracts_rightmost_untrusted_hop_for_configured_proxies(app):
    previous = app.config["TRUSTED_PROXY_COUNT"]
    try:
        app.config["TRUSTED_PROXY_COUNT"] = 1
        with app.test_request_context(
            "/login",
            environ_base={"REMOTE_ADDR": "10.0.0.1"},
            headers={"X-Forwarded-For": "192.0.2.99, 203.0.113.20"},
        ):
            assert web_app.get_client_ip() == "203.0.113.20"

        app.config["TRUSTED_PROXY_COUNT"] = 2
        with app.test_request_context(
            "/login",
            environ_base={"REMOTE_ADDR": "10.0.0.2"},
            headers={"X-Forwarded-For": "192.0.2.99, 203.0.113.20, 10.0.0.1"},
        ):
            assert web_app.get_client_ip() == "203.0.113.20"

        # Invalid or missing X-Forwarded-For safely falls back to REMOTE_ADDR.
        with app.test_request_context(
            "/login",
            environ_base={"REMOTE_ADDR": "10.0.0.2"},
            headers={"X-Forwarded-For": "not-an-ip, 10.0.0.1"},
        ):
            assert web_app.get_client_ip() == "10.0.0.2"
    finally:
        app.config["TRUSTED_PROXY_COUNT"] = previous


def test_login_rate_limits_5_per_minute_per_ip_and_per_email(
    app, client, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr(web_app.rate_limiter, "_clock", lambda: now[0])
    token = login_csrf(client)

    # 5 attempts from IP1 across distinct emails hit the per-IP cap on the 6th.
    for idx in range(5):
        res = client.post(
            "/login",
            environ_base={"REMOTE_ADDR": "203.0.113.1"},
            data={
                "email": f"user{idx}@alpha.test",
                "password": "wrong-password",
                "csrf_token": token,
            },
        )
        assert res.status_code == 401

    blocked_ip = client.post(
        "/login",
        environ_base={"REMOTE_ADDR": "203.0.113.1"},
        data={
            "email": "fresh@alpha.test",
            "password": "wrong-password",
            "csrf_token": token,
        },
    )
    assert blocked_ip.status_code == 429
    assert b"Too Many Requests" in blocked_ip.data
    assert b"Dashboard" not in blocked_ip.data
    assert "Retry-After" in blocked_ip.headers

    # A different IP still works for a fresh email, and hits the per-email cap
    # across multiple IPs after 5 total attempts on the same email.
    for idx in range(5):
        res = client.post(
            "/login",
            environ_base={"REMOTE_ADDR": f"203.0.113.{10 + idx}"},
            data={
                "email": "OWNER@alpha.test",
                "password": "wrong-password",
                "csrf_token": token,
            },
        )
        assert res.status_code == 401

    blocked_email = client.post(
        "/login",
        environ_base={"REMOTE_ADDR": "203.0.113.99"},
        data={
            "email": "owner@alpha.test",
            "password": "correct-test-password",
            "csrf_token": token,
        },
    )
    assert blocked_email.status_code == 429

    # After 60 seconds, the sliding window opens again.
    now[0] += 61.0
    allowed_again = client.post(
        "/login",
        environ_base={"REMOTE_ADDR": "203.0.113.99"},
        data={
            "email": "owner@alpha.test",
            "password": "correct-test-password",
            "csrf_token": token,
        },
    )
    assert allowed_again.status_code == 302


def test_order_rate_limits_20_per_10_minutes_per_ip_and_5_per_phone(
    app, client, set_cart, shop_ids, public_csrf_token, monkeypatch
):
    now = [2000.0]
    monkeypatch.setattr(web_app.rate_limiter, "_clock", lambda: now[0])
    shop_id, product_id = shop_ids

    # 20 orders from one IP with distinct phone numbers succeed; 21st returns 429.
    for idx in range(20):
        set_cart(shop_id, product_id)
        key = prepare_checkout_key(client)
        res = client.post(
            "/shop/alpha/place-order",
            environ_base={"REMOTE_ADDR": "198.51.100.1"},
            data={
                "name": "Buyer",
                "phone": f"98765432{idx:02d}",
                "fulfillment_type": "pickup",
                "checkout_key": key,
                "csrf_token": public_csrf_token,
            },
        )
        assert res.status_code == 200

    set_cart(shop_id, product_id)
    key = prepare_checkout_key(client)
    blocked_ip = client.post(
        "/shop/alpha/place-order",
        environ_base={"REMOTE_ADDR": "198.51.100.1"},
        data={
            "name": "Buyer",
            "phone": "9876543299",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert blocked_ip.status_code == 429
    assert b"Too Many Requests" in blocked_ip.data
    assert b"Dashboard" not in blocked_ip.data
    assert "Retry-After" in blocked_ip.headers

    # Different IPs using the same normalized phone number hit the per-phone cap at 5.
    for idx in range(5):
        set_cart(shop_id, product_id)
        key = prepare_checkout_key(client)
        phone_variant = "9998887776" if idx % 2 == 0 else "99988 87776"
        res = client.post(
            "/shop/alpha/place-order",
            environ_base={"REMOTE_ADDR": f"198.51.100.{30 + idx}"},
            data={
                "name": "Buyer",
                "phone": phone_variant,
                "fulfillment_type": "pickup",
                "checkout_key": key,
                "csrf_token": public_csrf_token,
            },
        )
        assert res.status_code == 200

    set_cart(shop_id, product_id)
    key = prepare_checkout_key(client)
    blocked_phone = client.post(
        "/shop/alpha/place-order",
        environ_base={"REMOTE_ADDR": "198.51.100.88"},
        data={
            "name": "Buyer",
            "phone": "9998887776",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert blocked_phone.status_code == 429

    # A blocked phone attempt does not block a different phone from that same IP.
    allowed_other_phone = client.post(
        "/shop/alpha/place-order",
        environ_base={"REMOTE_ADDR": "198.51.100.88"},
        data={
            "name": "Buyer",
            "phone": "9111222333",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert allowed_other_phone.status_code == 200

    with app.app_context():
        assert Order.query.count() == 26

    # After 10 minutes, both the previously capped IP and capped phone succeed again.
    now[0] += 601.0
    set_cart(shop_id, product_id)
    key = prepare_checkout_key(client)
    allowed_ip_again = client.post(
        "/shop/alpha/place-order",
        environ_base={"REMOTE_ADDR": "198.51.100.1"},
        data={
            "name": "Buyer",
            "phone": "9876543299",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert allowed_ip_again.status_code == 200

    set_cart(shop_id, product_id)
    key = prepare_checkout_key(client)
    allowed_phone_again = client.post(
        "/shop/alpha/place-order",
        environ_base={"REMOTE_ADDR": "198.51.100.99"},
        data={
            "name": "Buyer",
            "phone": "9998887776",
            "fulfillment_type": "pickup",
            "checkout_key": key,
            "csrf_token": public_csrf_token,
        },
    )
    assert allowed_phone_again.status_code == 200
