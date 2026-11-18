"""Optional real-PostgreSQL coverage for Buddy's advisory checkout lock."""

import os
import threading

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from database import BUDDY_CHECKOUT_LOCK_NAMESPACE
from tests.postgres_test_config import (
    NORMAL_DATABASE_URL,
    POSTGRES_TEST_DATABASE_URL,
)
from tests.test_postgres_checkout_idempotency_integration import (
    DatabaseIdentityVerificationError,
    database_identity,
    read_database_identity,
)


@pytest.mark.postgres_integration
def test_postgres_advisory_lock_serializes_one_shop():
    if not POSTGRES_TEST_DATABASE_URL:
        pytest.skip("BUDDY_TEST_DATABASE_URL is not configured")
    if not NORMAL_DATABASE_URL:
        pytest.skip("DATABASE_URL is unavailable for test-database safety check")
    expected_name = os.environ.get("BUDDY_TEST_DATABASE_NAME")
    if not expected_name:
        pytest.skip("BUDDY_TEST_DATABASE_NAME is required for the safety check")

    test_url = make_url(POSTGRES_TEST_DATABASE_URL)
    normal_url = make_url(NORMAL_DATABASE_URL)
    if database_identity(test_url) == database_identity(normal_url):
        pytest.skip(
            "refusing to run against DATABASE_URL; "
            "use a separate BUDDY_TEST_DATABASE_URL"
        )
    if test_url.drivername.split("+")[0] != "postgresql":
        pytest.skip("BUDDY_TEST_DATABASE_URL must be PostgreSQL")
    if normal_url.drivername.split("+")[0] != "postgresql":
        pytest.skip("DATABASE_URL must be PostgreSQL for test-database safety comparison")
    if test_url.database != expected_name:
        pytest.skip("test URL database does not match BUDDY_TEST_DATABASE_NAME")

    try:
        test_identity = read_database_identity(POSTGRES_TEST_DATABASE_URL)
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
    if test_identity[0] != expected_name:
        pytest.skip("connected PostgreSQL database name did not match expected test database")
    if test_identity == normal_identity:
        pytest.skip("test database resolves to the normal database identity")

    engine = create_engine(POSTGRES_TEST_DATABASE_URL)
    first_has_lock = threading.Event()
    release_first = threading.Event()
    second_has_lock = threading.Event()
    failures = []

    def acquire_first_lock():
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "SELECT pg_advisory_xact_lock("
                        ":lock_namespace, :shop_id"
                        ")"
                    ),
                    {"lock_namespace": BUDDY_CHECKOUT_LOCK_NAMESPACE, "shop_id": 1}
                )
                first_has_lock.set()
                release_first.wait(timeout=5)
        except Exception as error:
            failures.append(error)

    def acquire_second_lock():
        try:
            assert first_has_lock.wait(timeout=5)
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "SELECT pg_advisory_xact_lock("
                        ":lock_namespace, :shop_id"
                        ")"
                    ),
                    {"lock_namespace": BUDDY_CHECKOUT_LOCK_NAMESPACE, "shop_id": 1}
                )
                second_has_lock.set()
        except Exception as error:
            failures.append(error)

    first = threading.Thread(target=acquire_first_lock)
    second = threading.Thread(target=acquire_second_lock)
    first.start()
    assert first_has_lock.wait(timeout=5)
    second.start()
    assert not second_has_lock.wait(timeout=0.2)
    release_first.set()
    first.join(timeout=5)
    second.join(timeout=5)
    engine.dispose()

    assert not failures
    assert second_has_lock.is_set()
