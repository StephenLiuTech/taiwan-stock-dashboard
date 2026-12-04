"""Deployment permissions and logical backup tests on a disposable server."""

import os
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from secrets import token_hex
from time import perf_counter
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

import pams.composition
from config import get_settings
from database.preflight import (
    ALL_TABLES,
    DAILY_REPORT,
    DASHBOARD,
    RuntimeRoles,
    validate_deployment,
)
from database.provider import DatabaseAccessError, open_database
from domain import Currency, Holding, Liability, LiabilityType, Market
from pams.application import AddTransactionCommand
from pams.application.send_daily_report import EmailEnvelope
from pams.composition import (
    compose_application,
    compose_daily_report,
    compose_ledger_operations,
)
from scripts import database_backup
from services import TransactionEngine
from tests.test_postgresql_integration import (
    POSTGRESQL_URL,
    StaticProvider,
    isolated_postgresql_database,
)
from tests.test_postgresql_integration import postgresql_url as postgresql_url

pytestmark = pytest.mark.skipif(
    not POSTGRESQL_URL, reason="PAMS_TEST_POSTGRESQL_URL is not configured"
)
WHEN = date(2026, 7, 22)
PROVIDERS = (StaticProvider(Market.TWSE), StaticProvider(Market.TPEX))


@pytest.fixture
def role_urls(postgresql_url: str) -> Iterator[tuple[RuntimeRoles, dict[str, str]]]:
    suffix = uuid4().hex[:12]
    names = {
        key: f"pams_{key}_{suffix}"
        for key in ("dashboard", "report", "checker", "migration")
    }
    target = urlsplit(postgresql_url)
    database = sql.Identifier(target.path[1:])
    urls = {}
    created = []
    with psycopg.connect(postgresql_url, autocommit=True) as admin:
        try:
            revoke = sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC")
            admin.execute(revoke.format(database))
            admin.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
            for key, name in names.items():
                ident = sql.Identifier(name)
                password = token_hex(24)
                admin.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        ident, sql.Literal(password)
                    )
                )
                created.append(ident)
                admin.execute(
                    sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        database, ident
                    )
                )
                admin.execute(
                    sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(ident)
                )
                host = target.netloc.rsplit("@", 1)[-1]
                urls[key] = urlunsplit(
                    target._replace(netloc=f"{name}:{password}@{host}")
                )
            admin.execute(
                sql.SQL("ALTER SCHEMA public OWNER TO {}").format(
                    sql.Identifier(names["migration"])
                )
            )
            owner = open_database(urls["migration"])
            with closing(owner.connection):
                assert owner.manage_schema() == 17
                assert owner.manage_schema() == 17
            with psycopg.connect(urls["migration"]) as migration:
                migration.execute("ALTER TABLE transactions DROP COLUMN gross_amount")
                migration.execute("DELETE FROM schema_version WHERE version=17")
            upgraded = open_database(urls["migration"])
            with closing(upgraded.connection):
                assert upgraded.manage_schema(upgrade=True) == 17
            for key, grants in (
                ("dashboard", DASHBOARD),
                ("report", DAILY_REPORT),
                ("checker", {"schema_version": "SELECT"}),
            ):
                for table, privileges in grants.items():
                    admin.execute(
                        sql.SQL("GRANT {} ON TABLE public.{} TO {}").format(
                            sql.SQL(", ".join(privileges.split())),
                            sql.Identifier(table),
                            sql.Identifier(names[key]),
                        )
                    )
            yield RuntimeRoles(
                names["dashboard"], names["report"], names["migration"]
            ), urls
        finally:
            for ident in reversed(created):
                admin.execute(
                    sql.SQL("REASSIGN OWNED BY {} TO pams_test").format(ident)
                )
                admin.execute(sql.SQL("DROP OWNED BY {}").format(ident))
                admin.execute(sql.SQL("DROP ROLE {}").format(ident))


def _configure(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("PAMS_DATABASE_URL", url)
    get_settings.cache_clear()


def _populate(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    _configure(monkeypatch, url)
    with compose_ledger_operations(providers=PROVIDERS) as app:
        repos = app.repositories
        repos.liabilities.upsert(
            Liability(
                id="margin-fixture",
                liability_type=LiabilityType.MARGIN_FINANCING,
                principal=Decimal("0"),
                currency=Currency.TWD,
            )
        )
        buy = AddTransactionCommand(
            symbol="0050",
            market="TWSE",
            transaction_type="buy",
            trade_date=WHEN,
            settlement_date=WHEN,
            quantity=Decimal("10"),
            price=Decimal("90.125"),
            fees=Decimal("1.25"),
            taxes=Decimal("0"),
            currency="TWD",
        )
        app.add_transaction.execute(buy, apply=False)
        assert repos.transactions.list_all() == []
        app.add_transaction.execute(buy)
        app.add_transaction.execute(
            replace(buy, symbol="2330", financing_type="margin")
        )
        assert len(repos.margin_positions.list_all()) == 1


def test_least_privilege_roles_and_read_only_preflight(
    role_urls: tuple[RuntimeRoles, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    roles, urls = role_urls
    checker = open_database(urls["checker"])
    with closing(checker.connection):
        checker.connection.execute("BEGIN READ ONLY")
        assert (
            checker.connection.execute("SHOW transaction_read_only").fetchone()[0]
            == "on"
        )
        assert validate_deployment(checker, roles) == 17
    for key, denied_dml in (
        ("dashboard", "DELETE FROM report_deliveries"),
        ("report", "DELETE FROM transactions"),
    ):
        with psycopg.connect(urls[key], autocommit=True) as conn:
            for statement in (
                "CREATE TABLE denied(id integer)",
                "ALTER TABLE holdings ADD COLUMN denied text",
                "DROP TABLE holdings",
                "CREATE INDEX denied ON holdings(symbol)",
                "UPDATE schema_version SET version=17",
                denied_dml,
                sql.SQL("SET ROLE {}").format(sql.Identifier(roles.migration)),
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege) as denied:
                    conn.execute(statement)
                assert denied.value.sqlstate == "42501"
            print(
                f"{key}: denied CREATE, ALTER, DROP, CREATE INDEX, metadata DML, unrelated DML and SET ROLE (42501)"
            )
    _populate(monkeypatch, urls["dashboard"])
    try:
        _configure(monkeypatch, urls["report"])
        with compose_application(providers=PROVIDERS) as app:
            result = app.update_portfolio.execute(WHEN)
            assert result.totals is not None
            assert app.update_portfolio.execute(WHEN, force=True).totals is not None
            assert app.repositories.annual_pnl_snapshots.get_by_date(WHEN)
        monkeypatch.setenv("PAMS_EMAIL_FROM", "test@example.invalid")
        monkeypatch.setenv("PAMS_EMAIL_TO", "test-recipient@example.invalid")
        monkeypatch.setenv("PAMS_EMAIL_TRANSPORT", "smtp")
        monkeypatch.setenv("PAMS_SMTP_HOST", "example.invalid")
        monkeypatch.setenv("PAMS_SMTP_USERNAME", "test")
        monkeypatch.setenv("PAMS_SMTP_PASSWORD", "test")
        get_settings.cache_clear()
        sent: list[EmailEnvelope] = []

        class TestTransport:
            def __init__(self, *args: object) -> None:
                pass

            def send(self, envelope: EmailEnvelope) -> None:
                sent.append(envelope)

        monkeypatch.setattr(pams.composition, "SMTPEmailTransport", TestTransport)
        with compose_daily_report(providers=PROVIDERS) as report:
            monkeypatch.setattr(report.send_daily_report, "_dividend_events", None)
            assert (
                report.send_daily_report.execute(WHEN, dry_run=True).status == "dry_run"
            )
            assert report.send_daily_report.execute(WHEN).status == "sent"
            assert report.send_daily_report.execute(WHEN).status == "already_sent"
        assert len(sent) == 1
        with psycopg.connect(urls["migration"]) as owner:
            owner.execute(
                sql.SQL("REVOKE INSERT ON report_deliveries FROM {}").format(
                    sql.Identifier(roles.daily_report)
                )
            )
        checker = open_database(urls["checker"])
        with closing(checker.connection):
            checker.connection.execute("BEGIN READ ONLY")
            with pytest.raises(
                DatabaseAccessError, match="missing INSERT on report_deliveries"
            ):
                validate_deployment(checker, roles)
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    ("statement", "issue"),
    (
        (
            "ALTER TABLE transactions DROP COLUMN gross_amount",
            "transactions.gross_amount",
        ),
        (
            "ALTER TABLE report_deliveries DROP CONSTRAINT report_deliveries_report_type_report_date_recipient_key",
            "unique constraint: report_deliveries",
        ),
    ),
)
def test_postgresql_preflight_rejects_unchanged_version_with_schema_drift(
    role_urls: tuple[RuntimeRoles, dict[str, str]], statement: str, issue: str
) -> None:
    roles, urls = role_urls
    with psycopg.connect(urls["migration"]) as owner:
        owner.execute(statement)
    checker = open_database(urls["checker"])
    with closing(checker.connection):
        checker.connection.execute("BEGIN READ ONLY")
        assert checker.validate_schema() == 17
        with pytest.raises(DatabaseAccessError, match=issue):
            validate_deployment(checker, roles)


def test_preflight_detects_public_membership_column_and_checker_grants(
    role_urls: tuple[RuntimeRoles, dict[str, str]], postgresql_url: str
) -> None:
    roles, urls = role_urls
    with psycopg.connect(postgresql_url) as admin:
        admin.execute("GRANT DELETE ON holdings TO PUBLIC")
        admin.execute(
            sql.SQL("GRANT UPDATE (quantity) ON transactions TO {}").format(
                sql.Identifier(roles.dashboard)
            )
        )
        admin.execute(
            sql.SQL("GRANT {} TO {}").format(
                sql.Identifier(roles.daily_report), sql.Identifier(roles.dashboard)
            )
        )
        checker_name = urlsplit(urls["checker"]).username
        assert checker_name is not None
        admin.execute(
            sql.SQL("GRANT SELECT ON holdings TO {} WITH GRANT OPTION").format(
                sql.Identifier(checker_name)
            )
        )
    checker = open_database(urls["checker"])
    with closing(checker.connection):
        checker.connection.execute("BEGIN READ ONLY")
        with pytest.raises(DatabaseAccessError) as captured:
            validate_deployment(checker, roles)
        message = str(captured.value)
        assert f"{roles.dashboard}: unexpected DELETE on holdings" in message
        assert (
            f"{roles.dashboard}: unexpected column grant UPDATE on transactions.quantity"
            in message
        )
        assert (
            f"{roles.dashboard}: elevated attributes, ownership, membership" in message
        )
        assert f"{checker_name}: unexpected SELECT grant option on holdings" in message


def _financial_state(url: str, monkeypatch: pytest.MonkeyPatch) -> tuple:
    _configure(monkeypatch, url)
    try:
        with compose_application(providers=PROVIDERS) as app:
            r = app.repositories
            holdings = r.holdings.list_all()
            transactions = r.transactions.list_all()
            replay = TransactionEngine(
                r.corporate_actions.list_all(),
                r.lot_allocations.list_all(),
                r.transaction_cost_pool_openings.list_all(),
            ).project_current_holdings(transactions, holdings)

            def shares(rows: Iterable[Holding]) -> list[tuple[str, Decimal, Decimal]]:
                return sorted((p.symbol, p.quantity, p.average_cost) for p in rows)

            assert shares(holdings) == shares(replay)
            daily = r.daily_snapshots.get_by_date(WHEN)
            annual = r.annual_pnl_snapshots.get_by_date(WHEN)
            assert (
                daily and annual and daily.total_unrealized_pnl == annual.unrealized_pnl
            )
            assert app.valuate_portfolio.execute().holdings
            return (
                shares(holdings),
                sorted(
                    (t.symbol, t.price, t.fees, t.settled_gross_amount)
                    for t in transactions
                ),
                r.margin_positions.list_all(),
                r.liabilities.list_all(),
                r.price_quotes.list_by_date(WHEN),
                r.position_snapshots.list_by_date(WHEN),
                daily,
                annual,
                {
                    table: app.connection.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0]
                    for table in sorted(ALL_TABLES)
                },
            )
    finally:
        get_settings.cache_clear()


def test_postgresql_logical_backup_and_restore(
    postgresql_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    container = os.getenv("PAMS_TEST_POSTGRESQL_CONTAINER", "pams-test-postgresql")
    assert container == "pams-test-postgresql"

    def docker(*args: str) -> list[str]:
        return ["docker", "exec", *args]

    published = subprocess.check_output(
        ["docker", "port", container, "5432/tcp"], text=True
    ).strip()
    assert published == f"127.0.0.1:{urlsplit(postgresql_url).port}"
    label = subprocess.check_output(
        [
            "docker",
            "inspect",
            "--format",
            '{{index .Config.Labels "org.pams.purpose"}}',
            container,
        ],
        text=True,
    ).strip()
    assert label == "phase21-test"
    source = open_database(postgresql_url)
    with closing(source.connection):
        source.manage_schema()
    _populate(monkeypatch, postgresql_url)
    try:
        with compose_application(providers=PROVIDERS) as app:
            app.update_portfolio.execute(WHEN)
        expected = _financial_state(postgresql_url, monkeypatch)
        assert expected[1][0][1:3] == (Decimal("90.125"), Decimal("1.25"))
        target = urlsplit(postgresql_url)

        class LocalTools(database_backup.Tools):
            def write(
                self, destination: Path, conn: dict, snapshot: str, tables: list[str]
            ) -> None:
                # The client inside the same isolated container sees its internal port.
                super().write(destination, {**conn, "port": 5432}, snapshot, tables)

        tools = LocalTools(docker("-i", container), docker("-i", container))
        start = perf_counter()
        folder = database_backup.create_backup(
            tmp_path,
            dict(
                host="127.0.0.1",
                port=target.port,
                dbname=target.path[1:],
                user="pams_test",
                password=unquote(target.password),
            ),
            tools,
        )
        archive = folder / database_backup.ARCHIVE
        manifest = database_backup.validated(folder)
        assert manifest["table_count"] == 21 and manifest["schema_version"] == 17
        assert manifest["transaction_count"] == 2
        assert manifest["latest_daily_snapshot"] == WHEN.isoformat()
        assert manifest["latest_annual_pnl_snapshot"] == WHEN.isoformat()
        assert manifest["sha256"] == database_backup.digest(archive)
        dump_seconds = perf_counter() - start
        with isolated_postgresql_database() as restored:
            start = perf_counter()
            with archive.open("rb") as input_file:
                subprocess.run(
                    docker(
                        "-i",
                        container,
                        "pg_restore",
                        "-U",
                        "pams_test",
                        "--no-owner",
                        "--no-acl",
                        "--exit-on-error",
                        "--single-transaction",
                        "-d",
                        urlsplit(restored).path[1:],
                    ),
                    stdin=input_file,
                    check=True,
                )
            restore_seconds = perf_counter() - start
            assert _financial_state(restored, monkeypatch) == expected
            print(
                f"pg_dump={dump_seconds:.3f}s pg_restore={restore_seconds:.3f}s bytes={archive.stat().st_size}"
            )
    finally:
        get_settings.cache_clear()
