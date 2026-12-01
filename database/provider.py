"""Database-provider selection driven by ``PAMS_DATABASE_URL``."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import psycopg

from core.constants import PROJECT_ROOT
from database.postgresql import (
    DatabaseDependencyError,
    PostgreSQLConnection,
    initialize_postgresql_database,
    initialize_postgresql_schema,
)
from database.schema import SCHEMA_VERSION, initialize_schema
from database.sqlite import SQLITE_URL_PREFIX, initialize_database

DatabaseBackend = Literal["sqlite", "postgresql"]


class DatabaseAccessError(ValueError):
    """A safe diagnostic for an unavailable database."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(f"{reason}: {message}")


class SchemaValidationError(DatabaseAccessError):
    """A runtime schema is missing, invalid, or incompatible."""

    def __init__(self, reason: str, actual: int | None, advice: str) -> None:
        self.actual = actual
        self.required = SCHEMA_VERSION
        super().__init__(
            reason,
            f"Schema version {actual if actual is not None else 'unknown'}; "
            f"required version {SCHEMA_VERSION}. {advice}",
        )


@dataclass(frozen=True)
class DatabaseHandle:
    """One selected database connection and safe display metadata."""

    url: str
    backend: DatabaseBackend
    connection: sqlite3.Connection | PostgreSQLConnection
    location: Path
    display_url: str

    def initialize_schema(self) -> None:
        if self.backend == "sqlite":
            initialize_schema(self.connection)  # type: ignore[arg-type]
        else:
            initialize_postgresql_schema(self.connection)  # type: ignore[arg-type]

    def schema_version(self) -> int:
        """Read and validate metadata without modifying the connected database."""
        try:
            if self.backend == "sqlite":
                tables = self.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT GLOB 'sqlite_*'"
                ).fetchall()
            else:
                tables = self.connection.execute(
                    "SELECT tablename FROM pg_catalog.pg_tables "
                    "WHERE schemaname = current_schema()"
                ).fetchall()
            names = {row[0] for row in tables}
            if "schema_version" not in names:
                if not names:
                    raise SchemaValidationError(
                        "schema_uninitialized",
                        None,
                        "Initialize the empty database with pams db init.",
                    )
                raise SchemaValidationError(
                    "schema_version_missing",
                    None,
                    "Restore or investigate schema metadata before any upgrade.",
                )
            rows = self.connection.execute(
                "SELECT version, applied_at FROM schema_version"
            ).fetchall()
        except (sqlite3.Error, psycopg.Error) as error:
            if isinstance(error, psycopg.OperationalError):
                raise DatabaseAccessError(
                    "connection_failed",
                    "Check the database service and connection settings.",
                ) from None
            raise SchemaValidationError(
                "schema_metadata_invalid",
                None,
                "Inspect schema metadata and permissions using a verified backup.",
            ) from None
        if not rows:
            raise SchemaValidationError(
                "schema_version_missing",
                None,
                "The version ledger is empty. Investigate or restore metadata.",
            )
        versions = [row[0] for row in rows]
        if (
            any(type(version) is not int or version <= 0 for version in versions)
            or len(versions) != len(set(versions))
            or any(not isinstance(row[1], str) or not row[1].strip() for row in rows)
        ):
            raise SchemaValidationError(
                "schema_metadata_invalid",
                None,
                "The version ledger is corrupt or ambiguous. Verify or restore it.",
            )
        return max(versions)

    def validate_schema(self) -> int:
        """Accept only the schema supported by this runtime."""
        version = self.schema_version()
        if version < SCHEMA_VERSION:
            raise SchemaValidationError(
                "schema_too_old",
                version,
                "Back up the database and use the explicitly approved pams db upgrade.",
            )
        if version > SCHEMA_VERSION:
            raise SchemaValidationError(
                "schema_too_new",
                version,
                "Use a compatible PAMS version. Downgrades are unsupported.",
            )
        return version

    def manage_schema(self, *, upgrade: bool = False) -> int:
        """Initialize an empty database or explicitly upgrade an older schema."""
        try:
            version = self.validate_schema()
        except SchemaValidationError as error:
            expected = "schema_too_old" if upgrade else "schema_uninitialized"
            if error.reason != expected:
                raise
            try:
                self.initialize_schema()
                version = self.validate_schema()
            except (sqlite3.Error, psycopg.Error, RuntimeError, ValueError) as failure:
                self.connection.rollback()
                raise DatabaseAccessError(
                    "schema_change_failed",
                    f"Schema operation failed ({type(failure).__name__}). "
                    "Verify the target and backup before attempting recovery.",
                ) from None
        return version

    def exists(self) -> bool:
        return self.backend == "postgresql" or self.location.exists()

    def size_bytes(self) -> int:
        if self.backend == "sqlite":
            return self.location.stat().st_size if self.location.exists() else 0
        row = self.connection.execute(
            "SELECT pg_database_size(current_database())"
        ).fetchone()
        return int(row[0]) if row else 0


def resolve_sqlite_path(database_url: str) -> Path:
    """Resolve a file-backed SQLite URL."""
    if not database_url.startswith(SQLITE_URL_PREFIX):
        raise ValueError("SQLite database URL must start with sqlite:///")
    raw_path = database_url.removeprefix(SQLITE_URL_PREFIX)
    if not raw_path or raw_path == ":memory:":
        raise ValueError("CLI requires a file-backed SQLite database")
    path = Path(raw_path)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


def redact_database_url(database_url: str) -> str:
    """Remove credentials from a database URL used in operational output."""
    parsed = urlsplit(database_url)
    if parsed.scheme not in {"postgresql", "postgres"}:
        return database_url
    hostname = parsed.hostname or ""
    if parsed.port:
        hostname = f"{hostname}:{parsed.port}"
    netloc = f"{parsed.username}@{hostname}" if parsed.username else hostname
    return urlunsplit(("postgresql", netloc, parsed.path, "", ""))


def open_database(database_url: str, *, create: bool = False) -> DatabaseHandle:
    """Connect to a database. Only explicit initialization may create SQLite files."""
    if database_url.startswith(SQLITE_URL_PREFIX):
        path = resolve_sqlite_path(database_url)
        if not create and not path.is_file():
            raise DatabaseAccessError(
                "database_not_found",
                f"Database does not exist: {path}. Use pams db init for an empty "
                "database or pams demo-data for isolated synthetic data.",
            )
        try:
            connection = initialize_database(database_url, create=create)
        except (sqlite3.Error, OSError):
            raise DatabaseAccessError(
                "connection_failed", "Check the SQLite path and filesystem permissions."
            ) from None
        return DatabaseHandle(
            database_url, "sqlite", connection, path, f"sqlite:///{path.as_posix()}"
        )
    if database_url.startswith(("postgresql://", "postgres://")):
        try:
            display_url = redact_database_url(database_url)
            connection = initialize_postgresql_database(database_url)
        except (psycopg.Error, DatabaseDependencyError, ValueError) as error:
            missing = getattr(error, "sqlstate", None) == "3D000" or (
                'database "' in str(error) and '" does not exist' in str(error)
            )
            if missing:
                raise DatabaseAccessError(
                    "database_not_found",
                    "The PostgreSQL database does not exist. Provision the intended database first.",
                ) from None
            raise DatabaseAccessError(
                "connection_failed",
                "Check the PostgreSQL service and connection settings.",
            ) from None
        return DatabaseHandle(
            database_url, "postgresql", connection, Path("PostgreSQL"), display_url
        )
    raise ValueError("PAMS_DATABASE_URL must use sqlite:/// or postgresql://")


def database_url_for_override(override: Path | None, configured_url: str) -> str:
    """Keep the legacy path override as an explicit SQLite test/local adapter."""
    if override is None:
        return configured_url
    return f"sqlite:///{override.expanduser().resolve().as_posix()}"
