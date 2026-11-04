"""Regression coverage for the paused WhatsApp endpoint."""

from database import Customer, Order, OrderItem, Product, Shop, User, db


def test_webhook_is_disabled_without_reading_or_reflecting_payload(app, client):
    payload = {
        "entry": [{
            "changes": [{
                "value": {
                    "messages": [{
                        "from": "sensitive-phone-number",
                        "text": {"body": "sensitive message"}
                    }]
                }
            }]
        }]
    }

    with app.app_context():
        counts_before = {
            "shops": Shop.query.count(),
            "products": Product.query.count(),
            "users": User.query.count(),
            "customers": Customer.query.count(),
            "orders": Order.query.count(),
            "order_items": OrderItem.query.count()
        }

    response = client.post("/webhook", json=payload)

    assert response.status_code == 404
    assert response.data == b"Not found."
    assert b"sensitive" not in response.data
    with app.app_context():
        assert {
            "shops": Shop.query.count(),
            "products": Product.query.count(),
            "users": User.query.count(),
            "customers": Customer.query.count(),
            "orders": Order.query.count(),
            "order_items": OrderItem.query.count()
        } == counts_before


def test_webhook_verification_requests_are_also_disabled(client):
    response = client.get(
        "/webhook?hub.mode=subscribe&hub.verify_token=attempted-token"
        "&hub.challenge=attempted-challenge"
    )

    assert response.status_code == 404
    assert response.data == b"Not found."
    assert b"attempted" not in response.data
