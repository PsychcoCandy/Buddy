"""Optional full-checkout PostgreSQL tests using only a disposable database.

The configured test schema must be dedicated and manually provisioned. These
tests only truncate application data inside that schema after live database
identity and schema-marker checks.
"""

from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
import importlib.util
import os
from pathlib import Path
import threading
import uuid
import re

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from database import (
    CheckoutContext, Order, OrderItem, Product, Shop, ShoppingCart,
    ShoppingCartItem, db
)
from tests.postgres_test_config import (
    NORMAL_DATABASE_URL,
    POSTGRES_TEST_DATABASE_URL,
)


TEST_SCHEMA_MARKER = "BUDDY_INTEGRATION_TEST_SCHEMA_V1"
EXPECTED_BUDDY_TABLES = {
    "shops", "users", "products", "customers", "orders", "order_items",
    "shopping_carts", "shopping_cart_items", "checkout_contexts",
}


class DatabaseIdentityVerificationError(RuntimeError):
    """A credential-safe description of one identity-read failure."""

    def __init__(self, phase, original_error):
        self.phase = phase
        self.original_error_type = type(original_error).__name__
        super().__init__(
            "database identity verification failed during "
            f"{phase} ({self.original_error_type})"
        )


def database_identity(url):
    return (
        url.drivername.split("+")[0],
        (url.host or "").lower(),
        url.port or 5432,
        url.database
    )


def read_database_identity(database_url):
    """Read a PostgreSQL identity without exposing connection credentials."""
    try:
        engine = create_engine(database_url)
    except Exception as error:
        raise DatabaseIdentityVerificationError("engine creation", error) from error

    connection = None
    try:
        try:
            connection = engine.connect()
        except Exception as error:
            raise DatabaseIdentityVerificationError(
                "connection acquisition", error
            ) from error

        try:
            return connection.execute(text("""
                SELECT current_database(),
                       COALESCE(inet_server_addr()::text, ''),
                       COALESCE(inet_server_port()::text, '')
            """)).one()
        except Exception as error:
            raise DatabaseIdentityVerificationError(
                "query/result retrieval", error
            ) from error
    finally:
        if connection is not None:
            connection.close()
        engine.dispose()


def read_schema_marker(database_url, schema_name):
    """Read only the dedicated-schema marker without exposing credentials."""
    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            return connection.execute(text("""
                SELECT obj_description(oid, 'pg_namespace')
                FROM pg_namespace WHERE nspname = :schema_name
            """), {"schema_name": schema_name}).scalar_one_or_none()
    finally:
        engine.dispose()


def require_disposable_postgres_url():
    if not POSTGRES_TEST_DATABASE_URL:
        pytest.skip("BUDDY_TEST_DATABASE_URL is not configured")
    expected_name = os.environ.get("BUDDY_TEST_DATABASE_NAME")
    schema_name = os.environ.get("BUDDY_TEST_SCHEMA")
    if not expected_name:
        pytest.skip("BUDDY_TEST_DATABASE_NAME is required before destructive tests")
    if not schema_name or not schema_name.replace("_", "a").isalnum() or schema_name[0].isdigit():
        pytest.skip("BUDDY_TEST_SCHEMA must be a valid dedicated schema name")
    if schema_name == "public":
        pytest.skip("BUDDY_TEST_SCHEMA must not be public")
    if (
        os.environ.get("BUDDY_ALLOW_DESTRUCTIVE_POSTGRES_TESTS")
        != "I_UNDERSTAND_THIS_DELETES_THE_TEST_DATABASE"
    ):
        pytest.skip("explicit destructive PostgreSQL test opt-in is required")
    if not NORMAL_DATABASE_URL:
        pytest.skip("DATABASE_URL is unavailable for test-database safety check")

    test_url = make_url(POSTGRES_TEST_DATABASE_URL)
    normal_url = make_url(NORMAL_DATABASE_URL)
    if database_identity(test_url) == database_identity(normal_url):
        pytest.skip("refusing to modify DATABASE_URL; use BUDDY_TEST_DATABASE_URL")
    if test_url.drivername.split("+")[0] != "postgresql":
        pytest.skip("BUDDY_TEST_DATABASE_URL must be PostgreSQL")
    if normal_url.drivername.split("+")[0] != "postgresql":
        pytest.skip(
            "DATABASE_URL must be PostgreSQL for test-database safety comparison"
        )
    if test_url.database != expected_name:
        pytest.skip("test URL database does not match BUDDY_TEST_DATABASE_NAME")

    # Independently verify the server-selected database before any destructive
    # cleanup. This is deliberately repeated by cleanup_test_schema().
    # Never include connection URLs or credentials in the skip/failure text.
    try:
        actual_identity = read_database_identity(POSTGRES_TEST_DATABASE_URL)
    except DatabaseIdentityVerificationError as error:
        raise pytest.skip.Exception(
            "unable to verify BUDDY_TEST_DATABASE_URL identity "
            f"during {error.phase} ({error.original_error_type})"
        ) from error

    try:
        normal_identity = read_database_identity(NORMAL_DATABASE_URL)
    except DatabaseIdentityVerificationError as error:
        raise pytest.skip.Exception(
            "unable to verify DATABASE_URL identity "
            f"during {error.phase} ({error.original_error_type})"
        ) from error
    if actual_identity[0] != expected_name:
        pytest.skip("connected PostgreSQL database name did not match expected test database")
    if actual_identity == normal_identity:
        pytest.skip("test database resolves to the normal database identity")

    try:
        marker = read_schema_marker(POSTGRES_TEST_DATABASE_URL, schema_name)
    except SQLAlchemyError:
        pytest.skip("unable to verify dedicated PostgreSQL test-schema marker")
    if marker != TEST_SCHEMA_MARKER:
        pytest.skip("dedicated test schema marker is missing or incorrect")
    return schema_name


def assert_active_orm_preflight(schema_name, require_all_tables):
    """Validate the exact ORM connection before it can alter test tables.

    ``schema_translate_map`` changes SQL compilation rather than PostgreSQL's
    search_path, so both the active bind option and catalog placement are
    checked through the same ``db.session`` that later performs cleanup.
    """
    if schema_name == "public":
        pytest.skip("integration schema must not be public")
    expected_database_name = os.environ.get("BUDDY_TEST_DATABASE_NAME")
    if not expected_database_name:
        pytest.skip("BUDDY_TEST_DATABASE_NAME is required before destructive tests")

    bind = db.session.get_bind()
    translate_map = bind.get_execution_options().get("schema_translate_map", {})
    if translate_map.get(None) != schema_name:
        pytest.skip("schema_translate_map is not configured for the test schema")

    active_database_name = db.session.execute(
        text("SELECT current_database()")
    ).scalar_one()
    if active_database_name != expected_database_name:
        pytest.skip("active ORM connection is not using the expected test database")

    try:
        expected_identity = read_database_identity(POSTGRES_TEST_DATABASE_URL)
    except DatabaseIdentityVerificationError as error:
        pytest.skip(
            "unable to verify expected test database identity "
            f"during {error.phase} ({error.original_error_type})"
        )

    active_identity = db.session.execute(text("""
        SELECT current_database(),
            COALESCE(inet_server_addr()::text, ''),
            COALESCE(inet_server_port()::text, '')
    """)).one()

    if tuple(active_identity) != tuple(expected_identity):
        pytest.skip(
            "active ORM connection does not match the verified test server identity"
        )

    schema_exists = db.session.execute(text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_namespace WHERE nspname = :schema_name
        )
    """), {"schema_name": schema_name}).scalar_one()
    if not schema_exists:
        pytest.skip("dedicated PostgreSQL test schema does not exist")

    marker = db.session.execute(text("""
        SELECT obj_description(oid, 'pg_namespace')
        FROM pg_namespace WHERE nspname = :schema_name
    """), {"schema_name": schema_name}).scalar_one_or_none()
    if marker != TEST_SCHEMA_MARKER:
        pytest.skip("dedicated test schema marker is missing or incorrect")

    rows = db.session.execute(text("""
        SELECT table_schema, table_name
        FROM information_schema.tables
        WHERE table_type = 'BASE TABLE'
          AND table_name = ANY(CAST(:table_names AS text[]))
          AND table_schema IN (:schema_name, 'public')
    """), {
        "table_names": sorted(EXPECTED_BUDDY_TABLES),
        "schema_name": schema_name,
    }).all()
    locations = {(row.table_schema, row.table_name) for row in rows}
    missing = EXPECTED_BUDDY_TABLES - {name for schema, name in locations if schema == schema_name}
    public_tables = {name for schema, name in locations if schema == "public"}
    if public_tables or (require_all_tables and missing):
        pytest.skip("Buddy tables are not isolated entirely in the dedicated test schema")


def assert_schema_placement(schema_name):
    """Require all model tables after translated metadata creation."""
    assert_active_orm_preflight(schema_name, require_all_tables=True)


def create_test_schema_after_preflight(schema_name):
    """Create metadata only after active-connection safety validation."""
    assert_active_orm_preflight(schema_name, require_all_tables=False)
    db.create_all()
    assert_schema_placement(schema_name)


@contextmanager
def disposable_postgres_checkout_app():
    """Load a separate Flask app and reset only the dedicated test database."""
    schema_name = require_disposable_postgres_url()
    environment_keys = (
        "DATABASE_URL",
        "SECRET_KEY",
        "BUDDY_BASE_DOMAIN",
        "SESSION_COOKIE_SECURE",
        "BUDDY_DB_SCHEMA"
    )
    previous_environment = {key: os.environ.get(key) for key in environment_keys}
    module_name = f"postgres_checkout_app_{uuid.uuid4().hex}"

    try:
        os.environ["DATABASE_URL"] = POSTGRES_TEST_DATABASE_URL
        os.environ["SECRET_KEY"] = "postgres-checkout-test-secret"
        os.environ["BUDDY_BASE_DOMAIN"] = "example.test"
        os.environ["SESSION_COOKIE_SECURE"] = "false"
        os.environ["BUDDY_DB_SCHEMA"] = schema_name

        module_path = Path(__file__).resolve().parents[1] / "web_app.py"
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.app.config.update(TESTING=True)

        with module.app.app_context():
            # No DDL, cleanup, or seed is permitted until the exact ORM
            # connection and post-creation table placement are verified.
            create_test_schema_after_preflight(schema_name)
            cleanup_test_schema(schema_name)
            shop = Shop(
                name="PostgreSQL Test Meats",
                subdomain="alpha",
                active=True,
                created_at=datetime.now()
            )
            db.session.add(shop)
            db.session.flush()
            product = Product(
                shop_id=shop.id,
                name="PostgreSQL Test Chicken",
                category="Chicken",
                price=Decimal("240.00"),
                active=True,
                created_at=datetime.now()
            )
            db.session.add(product)
            db.session.commit()
            shop_id, product_id = shop.id, product.id

        yield module, shop_id, product_id
    finally:
        try:
            if "module" in locals():
                with module.app.app_context():
                    db.session.remove()
                    cleanup_test_schema(schema_name)
        finally:
            for key, value in previous_environment.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def cleanup_test_schema(schema_name):
    """Clear rows only from the verified dedicated schema; never drop tables."""
    # Do not reuse a safety decision made earlier in the test session: DNS,
    # environment, schema marker, or configuration may have changed.
    validated_schema = require_disposable_postgres_url()
    if validated_schema != schema_name:
        pytest.skip("refusing cleanup because the validated schema changed")
    assert_schema_placement(schema_name)
    tables = [
        "order_items", "checkout_contexts", "orders", "shopping_cart_items",
        "shopping_carts", "customers", "products", "users", "shops"
    ]
    quoted_tables = ", ".join(f'"{schema_name}"."{table}"' for table in tables)
    db.session.execute(text(f"TRUNCATE TABLE {quoted_tables} RESTART IDENTITY CASCADE"))
    db.session.commit()


def prepare_client(module, cart_id, browser_id, csrf_token):
    app = module.app
    client = app.test_client()
    with client.session_transaction() as session:
        session["cart_id"] = cart_id
        session["csrf_token"] = csrf_token
    client.set_cookie(
        module.BROWSER_ID_COOKIE_NAME,
        module.signed_browser_identity(browser_id)
    )
    return client


def cart_for(app, shop_id, product_id):
    cart_id = f"postgres-cart-{uuid.uuid4().hex}"
    browser_id = f"postgres-browser-{uuid.uuid4().hex}"
    with app.app_context():
        now = datetime.now()
        db.session.add(ShoppingCart(
            cart_id=cart_id, shop_id=shop_id, browser_id=browser_id, revision=0,
            created_at=now, updated_at=now
        ))
        db.session.add(ShoppingCartItem(
            cart_id=cart_id, product_id=product_id, quantity_grams=500
        ))
        db.session.commit()
    return cart_id, browser_id


def checkout_context_for(module, shop_id, product_id):
    app = module.app
    cart_id, browser_id = cart_for(app, shop_id, product_id)
    client = app.test_client()
    with client.session_transaction() as session:
        session["cart_id"] = cart_id
    client.set_cookie(
        module.BROWSER_ID_COOKIE_NAME,
        module.signed_browser_identity(browser_id)
    )
    response = client.get("/shop/alpha/checkout")
    assert response.status_code == 200
    with client.session_transaction() as session:
        csrf_token = session["csrf_token"]
    with app.app_context():
        context = CheckoutContext.query.filter_by(cart_id=cart_id).one()
        return context.checkout_key, csrf_token, cart_id, browser_id


def submit_checkout(client, checkout_key, csrf_token):
    return client.post(
        "/shop/alpha/place-order",
        data={
            "name": "Postgres Customer",
            "phone": "9876543210",
            "fulfillment_type": "pickup",
            "checkout_key": checkout_key,
            "csrf_token": csrf_token
        }
    )


def response_checkout_key(response):
    match = re.search(br'name="checkout_key"\s+value="([^"]+)"', response.data)
    assert match is not None
    return match.group(1).decode()


@pytest.mark.postgres_integration
def test_postgres_concurrent_checkout_same_key_creates_one_order():
    with disposable_postgres_checkout_app() as (module, shop_id, product_id):
        checkout_key, csrf_token, cart_id, browser_id = checkout_context_for(
            module, shop_id, product_id
        )
        first_client = prepare_client(module, cart_id, browser_id, csrf_token)
        second_client = prepare_client(module, cart_id, browser_id, csrf_token)
        original_lock = module.acquire_shop_checkout_lock
        start_lock = threading.Barrier(2)
        responses = []

        def synchronized_lock(locked_shop_id):
            start_lock.wait(timeout=5)
            return original_lock(locked_shop_id)

        module.acquire_shop_checkout_lock = synchronized_lock

        def submit(client):
            responses.append(
                submit_checkout(
                    client,
                    checkout_key,
                    csrf_token
                )
            )

        first = threading.Thread(target=submit, args=(first_client,))
        second = threading.Thread(target=submit, args=(second_client,))
        first.start()
        second.start()
        first.join(timeout=10)
        second.join(timeout=10)

        assert not first.is_alive()
        assert not second.is_alive()
        assert [response.status_code for response in responses] == [200, 200]
        with module.app.app_context():
            assert Order.query.count() == 1
            assert OrderItem.query.count() == 1
            order = Order.query.one()
            assert order.checkout_key == checkout_key
            assert order.total == Decimal("120.00")
            context = CheckoutContext.query.filter_by(checkout_key=checkout_key).one()
            assert context.status == "completed"
            assert context.order_id == order.id
            assert db.session.get(ShoppingCart, cart_id).revision == 1
            assert ShoppingCartItem.query.filter_by(cart_id=cart_id).count() == 0
            item = OrderItem.query.one()
            assert item.quantity_grams == 500
            assert item.line_total == Decimal("120.00")


@pytest.mark.postgres_integration
def test_postgres_failed_checkout_does_not_consume_checkout_key():
    with disposable_postgres_checkout_app() as (module, shop_id, product_id):
        checkout_key, csrf_token, cart_id, browser_id = checkout_context_for(
            module, shop_id, product_id
        )
        client = prepare_client(module, cart_id, browser_id, csrf_token)
        original_order_number = module.get_next_order_number

        def fail_order_number(_shop_id):
            raise SQLAlchemyError("intentional PostgreSQL rollback")

        module.get_next_order_number = fail_order_number
        failed = submit_checkout(client, checkout_key, csrf_token)
        module.get_next_order_number = original_order_number

        assert failed.status_code == 500
        with module.app.app_context():
            assert Order.query.count() == 0
            assert OrderItem.query.count() == 0

        retry = submit_checkout(client, checkout_key, csrf_token)

        assert retry.status_code == 200
        with module.app.app_context():
            assert Order.query.count() == 1
            assert Order.query.one().checkout_key == checkout_key


@pytest.mark.postgres_integration
def test_postgres_concurrent_checkout_gets_share_one_context():
    with disposable_postgres_checkout_app() as (module, shop_id, product_id):
        cart_id, browser_id = cart_for(module.app, shop_id, product_id)
        clients = [module.app.test_client(), module.app.test_client()]
        for client in clients:
            with client.session_transaction() as session:
                session["cart_id"] = cart_id
            client.set_cookie(
                module.BROWSER_ID_COOKIE_NAME,
                module.signed_browser_identity(browser_id)
            )
        responses = []

        def open_checkout(client):
            responses.append(client.get("/shop/alpha/checkout"))

        threads = [threading.Thread(target=open_checkout, args=(client,)) for client in clients]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert all(not thread.is_alive() for thread in threads)
        assert [response.status_code for response in responses] == [200, 200]
        response_keys = {response_checkout_key(response) for response in responses}
        with module.app.app_context():
            contexts = CheckoutContext.query.filter_by(cart_id=cart_id).all()
            assert len(contexts) == 1
            assert contexts[0].status == "active"
            assert response_keys == {contexts[0].checkout_key}


@pytest.mark.postgres_integration
def test_postgres_mutation_invalidates_concurrent_checkout_context():
    with disposable_postgres_checkout_app() as (module, shop_id, product_id):
        checkout_key, csrf_token, cart_id, browser_id = checkout_context_for(
            module, shop_id, product_id
        )
        checkout_client = prepare_client(module, cart_id, browser_id, csrf_token)
        mutation_client = prepare_client(module, cart_id, browser_id, csrf_token)
        responses = []
        start = threading.Barrier(2)

        def submit_checkout():
            start.wait(timeout=5)
            responses.append(("checkout", submit_checkout_request(
                checkout_client, checkout_key, csrf_token
            )))

        def mutate_cart():
            start.wait(timeout=5)
            responses.append(("mutation", mutation_client.post(
                "/shop/alpha/update-cart",
                data={
                    "csrf_token": csrf_token,
                    "product_id": str(product_id),
                    "quantity": "1000",
                    "cart_revision": "0"
                }
            )))

        # Keep the public helper name below to avoid ambiguous test stack traces.
        first = threading.Thread(target=submit_checkout)
        second = threading.Thread(target=mutate_cart)
        first.start()
        second.start()
        first.join(timeout=10)
        second.join(timeout=10)
        assert not first.is_alive() and not second.is_alive()
        status_by_action = {name: response.status_code for name, response in responses}
        assert (status_by_action["checkout"], status_by_action["mutation"]) in {
            (200, 409), (409, 302)
        }
        with module.app.app_context():
            cart = db.session.get(ShoppingCart, cart_id)
            context = CheckoutContext.query.filter_by(checkout_key=checkout_key).one()
            if status_by_action["checkout"] == 200:
                order = Order.query.one()
                assert context.status == "completed"
                assert context.order_id == order.id
                assert cart.revision == 1
                assert ShoppingCartItem.query.filter_by(cart_id=cart_id).count() == 0
            else:
                assert Order.query.count() == 0
                assert context.status == "invalidated"
                assert context.order_id is None
                assert cart.revision == 1
                assert ShoppingCartItem.query.filter_by(cart_id=cart_id).one().quantity_grams == 1000


def submit_checkout_request(client, checkout_key, csrf_token):
    return submit_checkout(client, checkout_key, csrf_token)
