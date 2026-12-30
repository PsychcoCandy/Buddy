"""Shared isolated Flask application fixtures for Buddy's pytest suite."""

import os
import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from werkzeug.security import generate_password_hash
from tests.postgres_test_config import (
    NORMAL_DATABASE_URL,
    POSTGRES_TEST_DATABASE_URL,
)

# These must be set before importing web_app, which reads configuration at
# module import time. The test database is never the developer's PostgreSQL DB.
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["SECRET_KEY"] = "buddy-pytest-secret"
os.environ["BUDDY_BASE_DOMAIN"] = "example.test"
os.environ["SESSION_COOKIE_SECURE"] = "false"

from database import Product, Shop, User, ShoppingCart, ShoppingCartItem, db
from web_app import (
    BROWSER_ID_COOKIE_NAME, app as buddy_app, rate_limiter, signed_browser_identity
)


@pytest.fixture(scope="session")
def app():
    buddy_app.config.update(TESTING=True)
    return buddy_app


@pytest.fixture(autouse=True)
def isolated_database(app, tmp_path):
    """Create and remove test data exclusively in the in-memory SQLite DB."""
    previous_upload_folder = app.config.get("UPLOAD_FOLDER")
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "uploads")
    rate_limiter.clear()
    with app.app_context():
        assert str(db.engine.url).startswith("sqlite")
        db.drop_all()
        db.create_all()

        shop = Shop(
            name="Alpha Meats",
            subdomain="alpha",
            phone="9876543210",
            address="Test address",
            active=True,
            created_at=datetime.now()
        )
        db.session.add(shop)
        db.session.flush()

        db.session.add(User(
            shop_id=shop.id,
            name="Alpha Owner",
            email="owner@alpha.test",
            password_hash=generate_password_hash("correct-test-password"),
            role="owner",
            active=True,
            created_at=datetime.now()
        ))
        db.session.add(Product(
            shop_id=shop.id,
            name="Test Chicken",
            category="Chicken",
            price=Decimal("240.00"),
            active=True,
            created_at=datetime.now()
        ))
        db.session.commit()

    yield

    rate_limiter.clear()
    app.config["UPLOAD_FOLDER"] = previous_upload_folder
    with app.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def login(client):
    def _login():
        response = client.get("/login")
        assert response.status_code == 200
        with client.session_transaction() as session:
            csrf_token = session["csrf_token"]

        return client.post(
            "/login",
            data={
                "email": "owner@alpha.test",
                "password": "correct-test-password",
                "csrf_token": csrf_token
            }
        )

    return _login


@pytest.fixture
def csrf_token(client, login):
    login()
    response = client.get("/search-order")
    assert response.status_code == 200
    with client.session_transaction() as session:
        return session["csrf_token"]


@pytest.fixture
def public_csrf_token(client):
    response = client.get("/shop/alpha/menu")
    assert response.status_code == 200
    with client.session_transaction() as session:
        token = session["csrf_token"]
    assert client.post("/cart-bootstrap", data={"csrf_token": token}).status_code == 200
    return token


@pytest.fixture
def shop_ids(app):
    with app.app_context():
        shop = Shop.query.filter_by(subdomain="alpha").one()
        product = Product.query.filter_by(shop_id=shop.id).one()
        return shop.id, product.id


@pytest.fixture
def set_cart(client):
    def _set_cart(shop_id, product_id, quantity=500):
        cart_id = f"test-cart-{uuid.uuid4().hex}"
        browser_id = f"test-browser-{uuid.uuid4().hex}"
        with buddy_app.app_context():
            db.session.add(ShoppingCart(
                cart_id=cart_id, shop_id=shop_id, revision=0,
                browser_id=browser_id,
                created_at=datetime.now(), updated_at=datetime.now()
            ))
            db.session.add(ShoppingCartItem(
                cart_id=cart_id, product_id=product_id,
                quantity_grams=quantity
            ))
            db.session.commit()
        with client.session_transaction() as session:
            session.pop("cart", None)
            session.pop("checkout_context", None)
            session["cart_id"] = cart_id
        client.set_cookie(BROWSER_ID_COOKIE_NAME, signed_browser_identity(browser_id))

    return _set_cart
