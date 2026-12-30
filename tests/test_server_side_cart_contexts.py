"""Regression coverage for server-authoritative carts and checkout contexts."""

import re
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from database import (
    CheckoutContext, Order, Product, ShoppingCart, ShoppingCartItem, db
)
import web_app
from web_app import (
    BROWSER_ID_COOKIE_NAME,
    browser_identity_serializer,
    signed_browser_identity,
)


def checkout_key(client):
    response = client.get("/shop/alpha/checkout")
    assert response.status_code == 200
    match = re.search(br'name="checkout_key"\s+value="([^"]+)"', response.data)
    assert match is not None
    return match.group(1).decode()


def post(client, path, token, data):
    return client.post(path, data={"csrf_token": token, **data})


def test_cart_is_server_side_and_mutation_advances_revision(
    app, client, public_csrf_token, shop_ids
):
    shop_id, product_id = shop_ids
    added = post(client, "/shop/alpha/add-to-cart", public_csrf_token, {
        "product_id": str(product_id), "quantity": "500", "cart_revision": "0"
    })
    assert added.status_code == 302
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
        assert "cart" not in session
    with app.app_context():
        cart = db.session.get(ShoppingCart, cart_id)
        assert cart.shop_id == shop_id
        assert cart.revision == 1
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).one().quantity_grams == 500


def test_cart_mutation_rejects_missing_malformed_and_tampered_browser_cookies(
    client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    client.delete_cookie(BROWSER_ID_COOKIE_NAME)
    missing = post(client, "/shop/alpha/add-to-cart", public_csrf_token, {
        "product_id": str(product_id), "quantity": "500", "cart_revision": "0"
    })
    client.set_cookie(BROWSER_ID_COOKIE_NAME, "not-a-signed-cookie")
    malformed = post(client, "/shop/alpha/add-to-cart", public_csrf_token, {
        "product_id": str(product_id), "quantity": "500", "cart_revision": "0"
    })
    client.set_cookie(BROWSER_ID_COOKIE_NAME, "tampered")
    invalid = post(client, "/shop/alpha/add-to-cart", public_csrf_token, {
        "product_id": str(product_id), "quantity": "500", "cart_revision": "0"
    })
    client.set_cookie(
        BROWSER_ID_COOKIE_NAME,
        browser_identity_serializer().dumps({"browser_id": "too-short"})
    )
    invalid_payload = post(client, "/shop/alpha/add-to-cart", public_csrf_token, {
        "product_id": str(product_id), "quantity": "500", "cart_revision": "0"
    })
    assert [response.status_code for response in (missing, malformed, invalid, invalid_payload)] == [400] * 4
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    with client.application.app_context():
        assert db.session.get(ShoppingCart, cart_id).revision == 0


def test_missing_browser_cookie_cannot_view_cart_start_checkout_or_place_order(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    client.delete_cookie(BROWSER_ID_COOKIE_NAME)

    cart = client.get("/shop/alpha/cart")
    checkout = client.get("/shop/alpha/checkout")
    place_order = post(client, "/shop/alpha/place-order", public_csrf_token, {
        "checkout_key": "unknown-checkout-key", "name": "Test Customer",
        "phone": "9876543210",
    })

    assert [response.status_code for response in (cart, checkout, place_order)] == [400] * 3
    assert all(b"Cart unavailable." in response.data for response in (cart, checkout, place_order))
    assert all(b"refresh and try again" in response.data.lower() for response in (cart, checkout, place_order))
    with app.app_context():
        assert CheckoutContext.query.filter_by(cart_id=cart_id).count() == 0
        assert Order.query.count() == 0
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).count() == 1


def test_invalid_or_other_browser_cookie_cannot_access_an_existing_cart(
    app, client, set_cart, shop_ids
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)

    client.set_cookie(BROWSER_ID_COOKIE_NAME, "tampered")
    tampered_cart = client.get("/shop/alpha/cart")
    tampered_checkout = client.get("/shop/alpha/checkout")

    other_browser = "other-browser-identity-012345678901234567890123456789"
    client.set_cookie(BROWSER_ID_COOKIE_NAME, signed_browser_identity(other_browser))
    other_cart = client.get("/shop/alpha/cart")
    other_checkout = client.get("/shop/alpha/checkout")

    assert [response.status_code for response in (
        tampered_cart, tampered_checkout, other_cart, other_checkout
    )] == [400] * 4
    with app.app_context():
        assert CheckoutContext.query.count() == 0


def test_matching_browser_cookie_can_view_cart_and_start_checkout(
    client, set_cart, shop_ids
):
    set_cart(*shop_ids)
    assert client.get("/shop/alpha/cart").status_code == 200
    assert client.get("/shop/alpha/checkout").status_code == 200


def test_expired_browser_cookie_cannot_mutate_an_existing_cart(
    monkeypatch, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    monkeypatch.setattr(web_app, "BROWSER_ID_MAX_AGE_SECONDS", -1)
    expired = post(client, "/shop/alpha/add-to-cart", public_csrf_token, {
        "product_id": str(product_id), "quantity": "500", "cart_revision": "0"
    })
    cart = client.get("/shop/alpha/cart")
    checkout = client.get("/shop/alpha/checkout")
    assert expired.status_code == 400
    assert cart.status_code == 400
    assert checkout.status_code == 400


def test_cart_bootstrap_sets_a_host_only_securely_configured_cookie(
    app, client
):
    with client.session_transaction() as session:
        session["csrf_token"] = "csrf-token"
    development = client.post("/cart-bootstrap", data={"csrf_token": "csrf-token"})
    header = development.headers["Set-Cookie"]
    assert "buddy_browser=" in header
    assert "HttpOnly" in header
    assert "SameSite=Lax" in header
    assert "Path=/" in header
    assert "Domain=" not in header
    assert "Secure" not in header

    other_client = app.test_client()
    with other_client.session_transaction() as session:
        session["csrf_token"] = "other-csrf-token"
    app.config["SESSION_COOKIE_SECURE"] = True
    try:
        production = other_client.post(
            "/cart-bootstrap", data={"csrf_token": "other-csrf-token"}
        )
    finally:
        app.config["SESSION_COOKIE_SECURE"] = False
    assert "Secure" in production.headers["Set-Cookie"]
    assert "Domain=" not in production.headers["Set-Cookie"]


def test_second_same_origin_bootstrap_reuses_the_cookie_from_first_tab(app):
    """Models the browser cookie jar after the Web-Locks bootstrap handoff."""
    first_tab = app.test_client()
    with first_tab.session_transaction() as session:
        session["csrf_token"] = "first-csrf-token"
    first = first_tab.post("/cart-bootstrap", data={"csrf_token": "first-csrf-token"})
    first_cookie = first.headers["Set-Cookie"].split(";", 1)[0]

    second_tab = app.test_client()
    second_tab.set_cookie(*first_cookie.split("=", 1))
    with second_tab.session_transaction() as session:
        session["csrf_token"] = "second-csrf-token"
    second = second_tab.post("/cart-bootstrap", data={"csrf_token": "second-csrf-token"})
    assert second.status_code == 200
    assert "Set-Cookie" not in second.headers


def test_stale_cart_revision_cannot_mutate_twice(
    app, client, set_cart, public_csrf_token, shop_ids
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    first = post(client, "/shop/alpha/update-cart", public_csrf_token, {
        "product_id": str(product_id), "quantity": "750", "cart_revision": "0"
    })
    stale = post(client, "/shop/alpha/update-cart", public_csrf_token, {
        "product_id": str(product_id), "quantity": "1000", "cart_revision": "0"
    })
    assert first.status_code == 302
    assert stale.status_code == 409
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    with app.app_context():
        assert db.session.get(ShoppingCart, cart_id).revision == 1
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).one().quantity_grams == 750


def test_checkout_get_reuses_one_context_for_a_cart_revision(
    app, client, set_cart, shop_ids
):
    set_cart(*shop_ids)
    first = checkout_key(client)
    second = checkout_key(client)
    assert first == second
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    with app.app_context():
        assert CheckoutContext.query.filter_by(cart_id=cart_id).count() == 1


def _existing_context_for_cart(app, cart_id, shop_id):
    with app.app_context():
        cart = db.session.get(ShoppingCart, cart_id)
        context = CheckoutContext(
            checkout_key="existing-context-key-012345678901234567890123",
            shop_id=shop_id,
            cart_id=cart_id,
            cart_revision=cart.revision,
            cart_fingerprint=web_app.cart_fingerprint(
                ShoppingCartItem.query.filter_by(cart_id=cart_id).all()
            ),
            status=web_app.CHECKOUT_STATUS_ACTIVE,
            created_at=datetime.now(),
        )
        db.session.add(context)
        db.session.commit()
        return context.checkout_key


def _hide_existing_context_once(monkeypatch):
    """Force the first context lookup down the unique-conflict recovery path."""
    state = {"hidden": False}

    class Lookup:
        def __init__(self, filters):
            self.filters = filters

        def first(self):
            if not state["hidden"]:
                state["hidden"] = True
                return None
            return db.session.query(CheckoutContext).filter_by(**self.filters).first()

    class QueryProxy:
        def filter_by(self, **kwargs):
            return Lookup(kwargs)

    monkeypatch.setattr(CheckoutContext, "query", QueryProxy())


def test_expected_checkout_context_conflict_reloads_existing_context(
    monkeypatch, app, client, set_cart, shop_ids
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    existing_key = _existing_context_for_cart(app, cart_id, shop_id)
    def expected_conflict():
        raise IntegrityError(
            "insert checkout context", {}, Exception("uq_checkout_contexts_cart_revision")
        )

    with app.app_context():
        _hide_existing_context_once(monkeypatch)
        monkeypatch.setattr(db.session, "flush", expected_conflict)
        response = client.get("/shop/alpha/checkout")
    assert response.status_code == 200
    assert existing_key.encode() in response.data


def test_unrelated_checkout_context_conflict_is_not_recovered_as_a_race(
    monkeypatch, app, client, set_cart, shop_ids
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    _existing_context_for_cart(app, cart_id, shop_id)
    def unrelated_conflict():
        raise IntegrityError("insert checkout context", {}, Exception("other_constraint"))

    with app.app_context():
        _hide_existing_context_once(monkeypatch)
        monkeypatch.setattr(db.session, "flush", unrelated_conflict)
        response = client.get("/shop/alpha/checkout")
    assert response.status_code == 500


def test_stale_cookie_checkout_key_is_rejected_after_other_tab_mutates_cart(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key = checkout_key(client)
    with client.session_transaction() as session:
        cart_id = session["cart_id"]
        csrf = session["csrf_token"]

    stale_tab = app.test_client()
    with stale_tab.session_transaction() as session:
        session["cart_id"] = cart_id
        session["csrf_token"] = csrf
    with app.app_context():
        browser_id = db.session.get(ShoppingCart, cart_id).browser_id
    stale_tab.set_cookie(BROWSER_ID_COOKIE_NAME, signed_browser_identity(browser_id))

    changed = post(client, "/shop/alpha/update-cart", public_csrf_token, {
        "product_id": str(product_id), "quantity": "1000", "cart_revision": "0"
    })
    rejected = post(stale_tab, "/shop/alpha/place-order", csrf, {
        "checkout_key": key, "name": "Test Customer", "phone": "9876543210",
        "fulfillment_type": "pickup"
    })
    assert changed.status_code == 302
    assert rejected.status_code == 409
    with app.app_context():
        assert Order.query.count() == 0


def test_completed_checkout_retries_without_cart_or_customer_fields(
    app, client, set_cart, shop_ids, public_csrf_token
):
    set_cart(*shop_ids)
    key = checkout_key(client)
    first = post(client, "/shop/alpha/place-order", public_csrf_token, {
        "checkout_key": key, "name": "Test Customer", "phone": "9876543210",
        "fulfillment_type": "pickup"
    })
    retry = post(client, "/shop/alpha/place-order", public_csrf_token, {
        "checkout_key": key
    })
    assert first.status_code == 200
    assert retry.status_code == 200
    with app.app_context():
        assert Order.query.count() == 1


def test_completed_checkout_retry_requires_the_original_browser_cookie(
    app, client, set_cart, shop_ids, public_csrf_token
):
    shop_id, product_id = shop_ids
    set_cart(shop_id, product_id)
    key = checkout_key(client)
    first = post(client, "/shop/alpha/place-order", public_csrf_token, {
        "checkout_key": key, "name": "Test Customer", "phone": "9876543210",
        "fulfillment_type": "pickup"
    })
    assert first.status_code == 200

    with client.session_transaction() as session:
        cart_id = session["cart_id"]
    with app.app_context():
        cart = db.session.get(ShoppingCart, cart_id)
        browser_id = cart.browser_id
        context = CheckoutContext.query.filter_by(checkout_key=key).one()
        assert context.status == web_app.CHECKOUT_STATUS_COMPLETED
        assert ShoppingCartItem.query.filter_by(cart_id=cart_id).count() == 0

    client.delete_cookie(BROWSER_ID_COOKIE_NAME)
    denied = post(client, "/shop/alpha/place-order", public_csrf_token, {
        "checkout_key": key
    })
    assert denied.status_code == 400
    assert b"Cart unavailable." in denied.data
    assert b"refresh and try again" in denied.data.lower()
    assert b"Order" not in denied.data
    with app.app_context():
        assert Order.query.count() == 1

    client.set_cookie(BROWSER_ID_COOKIE_NAME, signed_browser_identity(browser_id))
    retry = post(client, "/shop/alpha/place-order", public_csrf_token, {
        "checkout_key": key
    })
    assert retry.status_code == 200
    with app.app_context():
        assert Order.query.count() == 1


def test_same_cart_id_can_make_a_later_intentional_order(
    app, client, set_cart, shop_ids, public_csrf_token
):
    _, product_id = shop_ids
    set_cart(*shop_ids)
    first_key = checkout_key(client)
    assert post(client, "/shop/alpha/place-order", public_csrf_token, {
        "checkout_key": first_key, "name": "Test Customer", "phone": "9876543210",
        "fulfillment_type": "pickup"
    }).status_code == 200
    with client.session_transaction() as session:
        cart_id = session["cart_id"]

    # Checkout cleared items and advanced this same durable cart to revision 1.
    added = post(client, "/shop/alpha/add-to-cart", public_csrf_token, {
        "product_id": str(product_id), "quantity": "500", "cart_revision": "1"
    })
    assert added.status_code == 302
    second_key = checkout_key(client)
    assert second_key != first_key
    assert post(client, "/shop/alpha/place-order", public_csrf_token, {
        "checkout_key": second_key, "name": "Test Customer", "phone": "9876543210",
        "fulfillment_type": "pickup"
    }).status_code == 200
    with app.app_context():
        assert db.session.get(ShoppingCart, cart_id).revision == 3
        assert Order.query.count() == 2


def test_shared_browser_identity_converges_first_adds_on_one_cart(
    app, client, public_csrf_token, shop_ids
):
    shop_id, first_product_id = shop_ids
    with app.app_context():
        second = Product(
            shop_id=shop_id, name="Second Chicken", category="Chicken",
            price=Decimal("260.00"), active=True, created_at=datetime.now()
        )
        db.session.add(second)
        db.session.commit()
        second_product_id = second.id

    browser_id = "shared-browser-identity-012345678901234567890123456789"
    second_tab = app.test_client()
    with second_tab.session_transaction() as session:
        session["csrf_token"] = public_csrf_token
    client.set_cookie(BROWSER_ID_COOKIE_NAME, signed_browser_identity(browser_id))
    second_tab.set_cookie(BROWSER_ID_COOKIE_NAME, signed_browser_identity(browser_id))
    first = client.post("/shop/alpha/add-to-cart", data={
        "csrf_token": public_csrf_token,
        "product_id": str(first_product_id), "quantity": "500", "cart_revision": "0"
    })
    second_response = second_tab.post("/shop/alpha/add-to-cart", data={
        "csrf_token": public_csrf_token,
        "product_id": str(second_product_id), "quantity": "500", "cart_revision": "0"
    })
    assert first.status_code == 302
    assert second_response.status_code == 302
    with app.app_context():
        cart = ShoppingCart.query.filter_by(shop_id=shop_id, browser_id=browser_id).one()
        assert cart.revision == 2
        assert {
            item.product_id for item in ShoppingCartItem.query.filter_by(cart_id=cart.cart_id)
        } == {first_product_id, second_product_id}


def test_server_cart_constraints_exist_and_reject_invalid_values(app, shop_ids):
    names = {
        constraint.name
        for table in (ShoppingCart.__table__, ShoppingCartItem.__table__, CheckoutContext.__table__)
        for constraint in table.constraints
    }
    assert {
        "ck_shopping_carts_revision_nonnegative",
        "ck_cart_items_quantity_positive",
        "ck_checkout_contexts_status",
        "ck_checkout_contexts_revision_nonnegative",
    } <= names

    shop_id, product_id = shop_ids
    with app.app_context():
        db.session.add(ShoppingCart(
            cart_id="invalid-cart", shop_id=shop_id,
            browser_id="invalid-browser-0123456789", revision=-1,
            created_at=datetime.now(), updated_at=datetime.now()
        ))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()

        cart = ShoppingCart(
            cart_id="valid-cart", shop_id=shop_id,
            browser_id="valid-browser-01234567890", revision=0,
            created_at=datetime.now(), updated_at=datetime.now()
        )
        db.session.add(cart)
        db.session.commit()
        db.session.add(ShoppingCartItem(
            cart_id=cart.cart_id, product_id=product_id, quantity_grams=0
        ))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()
