"""Optional real-PostgreSQL coverage for Buddy's advisory checkout lock."""

import threading

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from database import BUDDY_CHECKOUT_LOCK_NAMESPACE
from tests.conftest import NORMAL_DATABASE_URL, POSTGRES_TEST_DATABASE_URL


def database_identity(url):
    """Compare database targets without exposing URL credentials in failures."""
    return (
        url.drivername.split("+")[0],
        (url.host or "").lower(),
        url.port or 5432,
        url.database
    )


@pytest.mark.postgres_integration
def test_postgres_advisory_lock_serializes_one_shop():
    if not POSTGRES_TEST_DATABASE_URL:
        pytest.skip("BUDDY_TEST_DATABASE_URL is not configured")
    if not NORMAL_DATABASE_URL:
        pytest.skip("DATABASE_URL is unavailable for test-database safety check")

    test_url = make_url(POSTGRES_TEST_DATABASE_URL)
    normal_url = make_url(NORMAL_DATABASE_URL)
    if database_identity(test_url) == database_identity(normal_url):
        pytest.skip(
            "refusing to run against DATABASE_URL; "
            "use a separate BUDDY_TEST_DATABASE_URL"
        )
    if test_url.drivername.split("+")[0] != "postgresql":
        pytest.skip("BUDDY_TEST_DATABASE_URL must be PostgreSQL")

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
