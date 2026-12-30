"""Regression tests for returning browser carts, per-shop carts, and plain HTTP/no-locks."""

from datetime import datetime, timedelta
from decimal import Decimal
import re

from database import Product, Shop, ShoppingCart, ShoppingCartItem, db, utc_now


def add_beta_shop(app):
    with app.app_context():
        beta = Shop(name="Beta Meats", subdomain="beta", active=True, created_at=utc_now())
        db.session.add(beta)
        db.session.flush()
        prod = Product(
            shop_id=beta.id,
            name="Beta Mutton",
            category="Mutton",
            price=Decimal("600.00"),
            active=True,
            created_at=utc_now(),
        )
        db.session.add(prod)
        db.session.commit()
        return beta.id, prod.id


def test_returning_browser_sees_existing_cart_immediately_and_old_items_cannot_reappear_unseen(
    app, client, shop_ids
):
    shop_id, product_id = shop_ids
    with app.app_context():
        second_prod = Product(
            shop_id=shop_id,
            name="Fresh Mutton",
            category="Mutton",
            price=Decimal("620.00"),
            active=True,
            created_at=utc_now(),
        )
        db.session.add(second_prod)
        db.session.commit()
        second_id = second_prod.id

    menu1 = client.get("/shop/alpha/menu")
    assert menu1.status_code == 200
    with client.session_transaction() as session:
        csrf1 = session["csrf_token"]

    assert client.post(
        "/shop/alpha/add-to-cart",
        data={
            "product_id": str(product_id),
            "quantity": "500",
            "cart_revision": "0",
            "csrf_token": csrf1,
        },
    ).status_code == 302

    # Simulate an older returning browser cart whose Flask session was cleared
    # while keeping the 30-day signed HttpOnly buddy_browser cookie.
    with app.app_context():
        cart = ShoppingCart.query.filter_by(shop_id=shop_id).one()
        cart.created_at = utc_now() - timedelta(minutes=10)
        db.session.commit()
    with client.session_transaction() as session:
        session.clear()

    # Returning to menu or cart immediately surfaces the existing cart and revision.
    menu2 = client.get("/shop/alpha/menu")
    assert menu2.status_code == 200
    assert b"Cart (1)" in menu2.data
    assert b"1 item(s) in your cart" in menu2.data
    rev = re.search(br'name="cart_revision" value="([^"]+)"', menu2.data).group(1).decode()
    assert rev == "1"

    cart2 = client.get("/shop/alpha/cart")
    assert cart2.status_code == 200
    assert b"Test Chicken" in cart2.data

    # Stale cart_revision=0 POST against an older unviewed session cart is rejected (409),
    # never silently merging onto unseen old items.
    with client.session_transaction() as session:
        session.pop("cart_id", None)
        session.pop("cart_ids", None)
        csrf2 = session["csrf_token"]
    stale_add = client.post(
        "/shop/alpha/add-to-cart",
        data={
            "product_id": str(second_id),
            "quantity": "250",
            "cart_revision": "0",
            "csrf_token": csrf2,
        },
    )
    assert stale_add.status_code == 409
    with app.app_context():
        items = ShoppingCartItem.query.all()
        assert len(items) == 1
        assert items[0].product_id == product_id


def test_shop_urls_keep_separate_carts_per_shop_for_same_browser(
    app, client, shop_ids
):
    alpha_id, alpha_product_id = shop_ids
    beta_id, beta_product_id = add_beta_shop(app)

    menu_alpha = client.get("/shop/alpha/menu")
    assert menu_alpha.status_code == 200
    with client.session_transaction() as session:
        csrf_token = session["csrf_token"]

    assert client.post(
        "/shop/alpha/add-to-cart",
        data={
            "product_id": str(alpha_product_id),
            "quantity": "500",
            "cart_revision": "0",
            "csrf_token": csrf_token,
        },
    ).status_code == 302

    # Switch to /shop/beta and add a Beta item in the same browser.
    menu_beta = client.get("/shop/beta/menu")
    assert menu_beta.status_code == 200
    assert b"Cart (" not in menu_beta.data
    assert client.post(
        "/shop/beta/add-to-cart",
        data={
            "product_id": str(beta_product_id),
            "quantity": "750",
            "cart_revision": "0",
            "csrf_token": csrf_token,
        },
    ).status_code == 302

    alpha_cart_res = client.get("/shop/alpha/cart")
    beta_cart_res = client.get("/shop/beta/cart")
    assert alpha_cart_res.status_code == 200
    assert beta_cart_res.status_code == 200
    assert b"Test Chicken" in alpha_cart_res.data
    assert b"Beta Mutton" not in alpha_cart_res.data
    assert b"Beta Mutton" in beta_cart_res.data
    assert b"Test Chicken" not in beta_cart_res.data

    # Checking out Beta clears ONLY Beta's cart, leaving Alpha's cart intact.
    beta_checkout = client.get("/shop/beta/checkout")
    assert beta_checkout.status_code == 200
    beta_key = re.search(br'name="checkout_key"\s+value="([^"]+)"', beta_checkout.data).group(1).decode()
    assert client.post(
        "/shop/beta/place-order",
        data={
            "name": "Beta Buyer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": beta_key,
            "csrf_token": csrf_token,
        },
    ).status_code == 200

    alpha_after = client.get("/shop/alpha/cart")
    beta_after = client.get("/shop/beta/cart")
    assert b"Test Chicken" in alpha_after.data
    assert b"Your cart is empty." in beta_after.data


def test_add_to_cart_works_on_plain_http_and_without_navigator_locks(
    app, client, shop_ids
):
    shop_id, product_id = shop_ids
    # Plain HTTP GET /shop/alpha/menu sets signed HttpOnly buddy_browser cookie directly
    # and renders enabled submit buttons without gating on navigator.locks.
    menu = client.get("/shop/alpha/menu", base_url="http://localhost")
    assert menu.status_code == 200
    set_cookie = menu.headers.get("Set-Cookie", "")
    assert "buddy_browser=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=Lax" in set_cookie
    assert b'data-cart-submit disabled' not in menu.data
    assert b"Your browser cannot safely prepare a cart" not in menu.data

    with client.session_transaction() as session:
        csrf_token = session["csrf_token"]

    # Submitting Add to Cart directly without calling /cart-bootstrap succeeds.
    add = client.post(
        "/shop/alpha/add-to-cart",
        base_url="http://localhost",
        data={
            "product_id": str(product_id),
            "quantity": "500",
            "cart_revision": "0",
            "csrf_token": csrf_token,
        },
    )
    assert add.status_code == 302
    with app.app_context():
        assert ShoppingCart.query.filter_by(shop_id=shop_id).count() == 1
        assert ShoppingCartItem.query.one().quantity_grams == 500
