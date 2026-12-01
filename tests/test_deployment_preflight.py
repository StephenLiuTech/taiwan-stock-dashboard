"""Verify selected schema invariants without changing data."""

from contextlib import closing
from pathlib import Path

import pytest

from database.preflight import validate_deployment
from database.provider import DatabaseAccessError, open_database


@pytest.mark.parametrize("damage", [None, "column", "constraint", "type"])
def test_sqlite_deployment_preflight_is_read_only(
    tmp_path: Path, damage: str | None
) -> None:
    path = tmp_path / "preflight.db"
    handle = open_database(f"sqlite:///{path.as_posix()}", create=True)
    with closing(handle.connection) as conn:
        handle.manage_schema()
        if damage == "column":
            conn.execute("ALTER TABLE transactions DROP COLUMN gross_amount")
        elif damage == "constraint":
            conn.execute("DROP INDEX ux_transactions_broker_order")
        elif damage == "type":
            conn.executescript(
                "ALTER TABLE schema_version RENAME TO schema_version_old;"
                "CREATE TABLE schema_version(version INTEGER PRIMARY KEY, applied_at BLOB);"
                "INSERT INTO schema_version SELECT * FROM schema_version_old;"
                "DROP TABLE schema_version_old;"
            )
        conn.commit()
        before = path.read_bytes()
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        if damage:
            with pytest.raises(DatabaseAccessError, match="schema_preflight_failed"):
                validate_deployment(handle)
        else:
            assert validate_deployment(handle) == 17
        assert statements and all(
            sql.lstrip()
            .upper()
            .startswith(
                (
                    "SELECT",
                    "-- PRAGMA TABLE_INFO=",
                    "-- PRAGMA FOREIGN_KEY_LIST=",
                    "-- PRAGMA INDEX_LIST=",
                    "-- PRAGMA INDEX_INFO=",
                )
            )
            for sql in statements
        )
        assert path.read_bytes() == before
