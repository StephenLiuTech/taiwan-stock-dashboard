"""Read-only runtime diagnostics and explicit schema management."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from database.provider import DatabaseAccessError, SchemaValidationError, open_database
from pams.cli import ExitCode, main
from tests.test_database import SCHEMA_6_FIXTURE


@pytest.mark.parametrize(
    ("definition", "reason", "version"),
    [
        ("", "schema_uninitialized", None),
        ("CREATE TABLE holdings (id TEXT)", "schema_version_missing", None),
        (
            "CREATE TABLE schema_version (version INTEGER, applied_at TEXT)",
            "schema_version_missing",
            None,
        ),
        (
            "CREATE TABLE schema_version (version INTEGER)",
            "schema_metadata_invalid",
            None,
        ),
        (
            "CREATE TABLE schema_version (version TEXT, applied_at TEXT); "
            "INSERT INTO schema_version VALUES ('bad','before')",
            "schema_metadata_invalid",
            None,
        ),
        (
            "CREATE TABLE schema_version (version INTEGER, applied_at TEXT); "
            "INSERT INTO schema_version VALUES (17,'before'),(17,'after')",
            "schema_metadata_invalid",
            None,
        ),
        (
            "CREATE TABLE schema_version (version INTEGER, applied_at TEXT); "
            "INSERT INTO schema_version VALUES (18,'future')",
            "schema_too_new",
            18,
        ),
        (SCHEMA_6_FIXTURE, "schema_too_old", 6),
    ],
)
def test_runtime_reports_schema_errors_without_writing(
    tmp_path: Path, definition: str, reason: str, version: int | None
) -> None:
    path = tmp_path / "test.db"
    with closing(sqlite3.connect(path)) as setup:
        setup.executescript(definition)
    before = path.read_bytes()
    handle = open_database(f"sqlite:///{path.as_posix()}")
    with closing(handle.connection):
        with pytest.raises(SchemaValidationError) as captured:
            handle.validate_schema()
    assert captured.value.reason == reason
    assert captured.value.actual == version
    assert captured.value.required == 17
    assert path.read_bytes() == before


def test_missing_database_is_not_created(tmp_path: Path) -> None:
    path = tmp_path / "absent" / "test.db"
    with pytest.raises(DatabaseAccessError, match="database_not_found"):
        open_database(f"sqlite:///{path.as_posix()}")
    assert not path.parent.exists()


def test_explicit_init_status_and_empty_seed_state(tmp_path: Path) -> None:
    path = tmp_path / "new.db"
    options = ["--database", str(path)]
    assert main(["db", "init", *options]) == ExitCode.SUCCESS
    before = path.read_bytes()
    assert main(["db", "init", *options]) == ExitCode.SUCCESS
    assert main(["db", "schema-status", *options]) == ExitCode.SUCCESS
    assert main(["db", "upgrade", *options]) == ExitCode.SUCCESS
    assert path.read_bytes() == before
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM holdings").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM liabilities").fetchone() == (0,)
        assert conn.execute(
            "SELECT COUNT(*) FROM transaction_cost_pool_openings"
        ).fetchone() == (0,)


def test_explicit_upgrade_preserves_legacy_financial_rows(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as setup:
        setup.executescript(SCHEMA_6_FIXTURE)
        trade = setup.execute("SELECT id, quantity, price FROM transactions").fetchall()
    options = ["--database", str(path)]
    assert main(["db", "init", *options]) == ExitCode.CONFIG_OR_DATABASE_ERROR
    assert main(["db", "upgrade", *options]) == ExitCode.SUCCESS
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone() == (
            17,
        )
        assert (
            conn.execute("SELECT id, quantity, price FROM transactions").fetchall()
            == trade
        )
        assert conn.execute("SELECT COUNT(*) FROM holdings").fetchone() == (2,)


def test_connection_failure_hides_connection_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from psycopg import OperationalError

    import database.provider

    def reject(url: str) -> None:
        raise OperationalError(f"Could not connect to {url}")

    monkeypatch.setattr(database.provider, "initialize_postgresql_database", reject)
    with pytest.raises(DatabaseAccessError, match="connection_failed") as captured:
        open_database("postgresql://tester:secret@example.invalid/database")
    assert "secret" not in str(captured.value)
    assert "example.invalid" not in str(captured.value)
