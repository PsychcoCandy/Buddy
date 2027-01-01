"""Pure unit tests for PostgreSQL integration-test safety gates; no DB access."""

import pytest
from types import SimpleNamespace

from tests import test_postgres_checkout_idempotency_integration as integration
from tests import postgres_test_config


class FakeResult:
    def __init__(self, value=None, rows=None):
        self.value = value
        self.rows = rows or []

    def scalar_one(self):
        return self.value

    def scalar_one_or_none(self):
        return self.value

    def all(self):
        return self.rows


class FakeBind:
    def __init__(self, translate_map):
        self.translate_map = translate_map

    def get_execution_options(self):
        return {"schema_translate_map": self.translate_map}


class FakeSession:
    """A deterministic active-ORM stand-in; it never opens a connection."""
    def __init__(self, translate_map={None: "buddy_integration_schema"}, results=()):
        self.bind = FakeBind(translate_map)
        self.results = list(results)
        self.statements = []

    def get_bind(self):
        return self.bind

    def execute(self, statement, *_args, **_kwargs):
        self.statements.append(str(statement))
        if not self.results:
            raise AssertionError("unexpected ORM SQL execution")
        return self.results.pop(0)


def active_preflight_results(*, database="buddy_integration", public_rows=()):
    return [
        FakeResult(database),
        FakeResult(True),
        FakeResult(integration.TEST_SCHEMA_MARKER),
        FakeResult(rows=list(public_rows)),
    ]


def configure_gate(monkeypatch):
    monkeypatch.setattr(
        integration, "POSTGRES_TEST_DATABASE_URL",
        "postgresql://test@alias-one:5432/buddy_integration"
    )
    monkeypatch.setattr(
        integration, "NORMAL_DATABASE_URL",
        "postgresql://normal@alias-two:5432/buddy_normal"
    )
    monkeypatch.setenv("BUDDY_TEST_DATABASE_NAME", "buddy_integration")
    monkeypatch.setenv("BUDDY_TEST_SCHEMA", "buddy_integration_schema")
    monkeypatch.setenv(
        "BUDDY_ALLOW_DESTRUCTIVE_POSTGRES_TESTS",
        "I_UNDERSTAND_THIS_DELETES_THE_TEST_DATABASE"
    )


def test_shared_database_urls_remain_captured_after_sqlite_switch(monkeypatch):
    captured_normal = postgres_test_config.NORMAL_DATABASE_URL
    captured_test = postgres_test_config.POSTGRES_TEST_DATABASE_URL

    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setenv("BUDDY_TEST_DATABASE_URL", "sqlite://")

    assert postgres_test_config.NORMAL_DATABASE_URL == captured_normal
    assert postgres_test_config.POSTGRES_TEST_DATABASE_URL == captured_test
    assert integration.NORMAL_DATABASE_URL == captured_normal
    assert integration.POSTGRES_TEST_DATABASE_URL == captured_test


class FakeIdentityResult:
    def one(self):
        return ("buddy_integration", "127.0.0.1", "5432")


class FakeIdentityConnection:
    def __init__(self, execute_error=None):
        self.execute_error = execute_error
        self.closed = False

    def execute(self, _statement):
        if self.execute_error is not None:
            raise self.execute_error
        return FakeIdentityResult()

    def close(self):
        self.closed = True


class FakeIdentityEngine:
    def __init__(self, connection=None, connect_error=None):
        self.connection = connection
        self.connect_error = connect_error
        self.disposed = False

    def connect(self):
        if self.connect_error is not None:
            raise self.connect_error
        return self.connection

    def dispose(self):
        self.disposed = True


def test_identity_reader_labels_engine_creation_failure_and_preserves_cause(monkeypatch):
    original_error = KeyError("credential-like-value-must-not-be-rendered")

    def fail_engine_creation(_url):
        raise original_error

    monkeypatch.setattr(integration, "create_engine", fail_engine_creation)

    with pytest.raises(integration.DatabaseIdentityVerificationError) as caught:
        integration.read_database_identity("postgresql://ignored")

    assert caught.value.phase == "engine creation"
    assert caught.value.original_error_type == "KeyError"
    assert caught.value.__cause__ is original_error
    assert "credential-like-value" not in str(caught.value)


def test_identity_reader_labels_connection_failure_and_preserves_cause(monkeypatch):
    original_error = KeyError("connection-detail-must-not-be-rendered")
    engine = FakeIdentityEngine(connect_error=original_error)
    monkeypatch.setattr(integration, "create_engine", lambda _url: engine)

    with pytest.raises(integration.DatabaseIdentityVerificationError) as caught:
        integration.read_database_identity("postgresql://ignored")

    assert caught.value.phase == "connection acquisition"
    assert caught.value.original_error_type == "KeyError"
    assert caught.value.__cause__ is original_error
    assert engine.disposed is True


def test_identity_reader_labels_query_failure_and_preserves_cause(monkeypatch):
    original_error = KeyError("query-detail-must-not-be-rendered")
    connection = FakeIdentityConnection(execute_error=original_error)
    engine = FakeIdentityEngine(connection=connection)
    monkeypatch.setattr(integration, "create_engine", lambda _url: engine)

    with pytest.raises(integration.DatabaseIdentityVerificationError) as caught:
        integration.read_database_identity("postgresql://ignored")

    assert caught.value.phase == "query/result retrieval"
    assert caught.value.original_error_type == "KeyError"
    assert caught.value.__cause__ is original_error
    assert connection.closed is True
    assert engine.disposed is True


def test_safety_gate_names_test_identity_failure_without_exposing_error(monkeypatch):
    configure_gate(monkeypatch)
    original_error = KeyError("test-connection-secret")

    def fail_test_identity(_url):
        raise integration.DatabaseIdentityVerificationError(
            "connection acquisition", original_error
        ) from original_error

    monkeypatch.setattr(integration, "read_database_identity", fail_test_identity)

    with pytest.raises(pytest.skip.Exception) as caught:
        integration.require_disposable_postgres_url()

    assert "BUDDY_TEST_DATABASE_URL identity" in str(caught.value)
    assert "connection acquisition" in str(caught.value)
    assert "test-connection-secret" not in str(caught.value)
    assert isinstance(caught.value.__cause__, integration.DatabaseIdentityVerificationError)


def test_safety_gate_names_normal_identity_failure_without_exposing_error(monkeypatch):
    configure_gate(monkeypatch)
    original_error = KeyError("normal-connection-secret")

    def test_then_fail_normal(url):
        if url == integration.POSTGRES_TEST_DATABASE_URL:
            return ("buddy_integration", "10.0.0.1", "5432")
        raise integration.DatabaseIdentityVerificationError(
            "query/result retrieval", original_error
        ) from original_error

    monkeypatch.setattr(integration, "read_database_identity", test_then_fail_normal)

    with pytest.raises(pytest.skip.Exception) as caught:
        integration.require_disposable_postgres_url()

    assert "DATABASE_URL identity" in str(caught.value)
    assert "query/result retrieval" in str(caught.value)
    assert "normal-connection-secret" not in str(caught.value)
    assert isinstance(caught.value.__cause__, integration.DatabaseIdentityVerificationError)


def test_safety_gate_rejects_sqlite_normal_url_before_any_identity_connection(monkeypatch):
    configure_gate(monkeypatch)
    identity_reads = []
    monkeypatch.setattr(integration, "NORMAL_DATABASE_URL", "sqlite://")
    monkeypatch.setattr(
        integration,
        "read_database_identity",
        lambda url: identity_reads.append(url),
    )

    with pytest.raises(pytest.skip.Exception, match="DATABASE_URL must be PostgreSQL"):
        integration.require_disposable_postgres_url()

    assert identity_reads == []


def test_safety_gate_with_postgresql_normal_url_runs_both_identity_checks(monkeypatch):
    configure_gate(monkeypatch)
    identity_reads = []

    def read_identity(url):
        identity_reads.append(url)
        if url == integration.POSTGRES_TEST_DATABASE_URL:
            return ("buddy_integration", "10.0.0.1", "5432")
        return ("buddy_normal", "10.0.0.2", "5432")

    monkeypatch.setattr(integration, "read_database_identity", read_identity)
    monkeypatch.setattr(
        integration,
        "read_schema_marker",
        lambda *_args: integration.TEST_SCHEMA_MARKER,
    )

    assert integration.require_disposable_postgres_url() == "buddy_integration_schema"
    assert identity_reads == [
        integration.POSTGRES_TEST_DATABASE_URL,
        integration.NORMAL_DATABASE_URL,
    ]


def test_safety_gate_rejects_url_aliases_that_resolve_to_same_database(monkeypatch):
    configure_gate(monkeypatch)
    monkeypatch.setattr(
        integration, "read_database_identity",
        lambda _url: ("buddy_integration", "10.0.0.1", "5432")
    )
    with pytest.raises(pytest.skip.Exception, match="normal database identity"):
        integration.require_disposable_postgres_url()


def test_safety_gate_rejects_mismatched_live_database_name(monkeypatch):
    configure_gate(monkeypatch)

    def fake_identity(url):
        if url == integration.POSTGRES_TEST_DATABASE_URL:
            return ("wrong_database", "10.0.0.1", "5432")
        return ("buddy_normal", "10.0.0.2", "5432")

    monkeypatch.setattr(integration, "read_database_identity", fake_identity)
    with pytest.raises(pytest.skip.Exception, match="did not match"):
        integration.require_disposable_postgres_url()


@pytest.mark.parametrize("marker", [None, "changed-marker"])
def test_safety_gate_rejects_a_missing_or_changed_schema_marker(monkeypatch, marker):
    configure_gate(monkeypatch)

    def fake_identity(url):
        if url == integration.POSTGRES_TEST_DATABASE_URL:
            return ("buddy_integration", "10.0.0.1", "5432")
        return ("buddy_normal", "10.0.0.2", "5432")

    monkeypatch.setattr(integration, "read_database_identity", fake_identity)
    monkeypatch.setattr(integration, "read_schema_marker", lambda *_args: marker)
    with pytest.raises(pytest.skip.Exception, match="marker"):
        integration.require_disposable_postgres_url()


def test_cleanup_never_executes_when_revalidation_fails(monkeypatch):
    executed = []

    def reject_revalidation():
        pytest.skip("marker is missing")

    monkeypatch.setattr(integration, "require_disposable_postgres_url", reject_revalidation)
    monkeypatch.setattr(
        integration.db.session,
        "execute",
        lambda *_args, **_kwargs: executed.append(True),
    )
    with pytest.raises(pytest.skip.Exception, match="marker"):
        integration.cleanup_test_schema("buddy_integration_schema")
    assert executed == []


def test_active_preflight_rejects_a_mismatched_active_orm_database(monkeypatch):
    monkeypatch.setenv("BUDDY_TEST_DATABASE_NAME", "buddy_integration")
    session = FakeSession(results=[FakeResult("wrong_database")])
    monkeypatch.setattr(integration.db, "session", session)

    with pytest.raises(pytest.skip.Exception, match="active ORM connection"):
        integration.assert_active_orm_preflight("buddy_integration_schema", False)
    assert len(session.statements) == 1


@pytest.mark.parametrize("translate_map", [{}, {None: "other_schema"}])
def test_active_preflight_rejects_missing_or_wrong_schema_translate_map(
    monkeypatch, translate_map
):
    monkeypatch.setenv("BUDDY_TEST_DATABASE_NAME", "buddy_integration")
    session = FakeSession(translate_map=translate_map)
    monkeypatch.setattr(integration.db, "session", session)

    with pytest.raises(pytest.skip.Exception, match="schema_translate_map"):
        integration.assert_active_orm_preflight("buddy_integration_schema", False)
    assert session.statements == []


def test_active_preflight_rejects_expected_buddy_tables_in_public(monkeypatch):
    monkeypatch.setenv("BUDDY_TEST_DATABASE_NAME", "buddy_integration")
    monkeypatch.setattr(
        integration,
        "read_database_identity",
        lambda _url: ("buddy_integration", "127.0.0.1", "5432"),
    )
    results = active_preflight_results(
        public_rows=[SimpleNamespace(table_schema="public", table_name="orders")]
    )
    results.insert(1, FakeIdentityResult())  # identity of the active connection
    session = FakeSession(results=results)
    monkeypatch.setattr(integration.db, "session", session)

    with pytest.raises(pytest.skip.Exception, match="not isolated"):
        integration.assert_active_orm_preflight("buddy_integration_schema", False)
    assert len(session.statements) == 5


def test_failed_active_preflight_prevents_metadata_creation(monkeypatch):
    called = []
    monkeypatch.setenv("BUDDY_TEST_DATABASE_NAME", "buddy_integration")
    session = FakeSession(results=[FakeResult("wrong_database")])
    monkeypatch.setattr(integration.db, "session", session)
    monkeypatch.setattr(integration.db, "create_all", lambda: called.append("create_all"))

    with pytest.raises(pytest.skip.Exception, match="active ORM connection"):
        integration.create_test_schema_after_preflight("buddy_integration_schema")
    assert called == []


def test_cleanup_rechecks_active_connection_before_truncate(monkeypatch):
    statements = []
    monkeypatch.setattr(
        integration, "require_disposable_postgres_url",
        lambda: "buddy_integration_schema",
    )

    def reject_active_connection(_schema_name):
        pytest.skip("active ORM connection changed")

    monkeypatch.setattr(integration, "assert_schema_placement", reject_active_connection)
    monkeypatch.setattr(
        integration.db.session,
        "execute",
        lambda statement, *_args, **_kwargs: statements.append(str(statement)),
    )

    with pytest.raises(pytest.skip.Exception, match="active ORM connection changed"):
        integration.cleanup_test_schema("buddy_integration_schema")
    assert not any("TRUNCATE" in statement for statement in statements)
