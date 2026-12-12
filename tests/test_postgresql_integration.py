"""Real PostgreSQL integration tests.

Set ``PAMS_TEST_POSTGRESQL_URL`` to a local pams_test database with a test-only role that can create databases.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

import database.provider
import pams.cli
import pams.composition
from database.postgresql import POSTGRESQL_SCHEMA, PostgreSQLConnection
from domain import Currency, Liability, LiabilityType, Market
from pams.application import AddTransactionCommand, MigrateDatabaseUseCase
from pams.application.send_daily_report import EmailEnvelope
from pams.cli import ExitCode, main
from pams.composition import (
    compose_application,
    compose_daily_report,
    compose_ledger_operations,
    compose_operations,
)
from tests.test_cli_composition import prepare_database

POSTGRESQL_URL = os.getenv("PAMS_TEST_POSTGRESQL_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRESQL_URL,
    reason="PAMS_TEST_POSTGRESQL_URL is not configured",
)


@contextmanager
def isolated_postgresql_database() -> Iterator[str]:
    assert POSTGRESQL_URL is not None
    url = urlsplit(POSTGRESQL_URL)
    if (
        url.scheme not in {"postgresql", "postgres"}
        or url.hostname not in {"127.0.0.1", "::1", "localhost"}
        or url.username != "pams_test"
        or not (url.path == "/pams_test" or url.path.startswith("/pams_test_"))
        or url.query
        or url.fragment
    ):
        pytest.fail("Integration tests require a loopback pams_test database and role")
    name = f"pams_test_{uuid4().hex}"
    with psycopg.connect(POSTGRESQL_URL, autocommit=True, connect_timeout=5) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                sql.Identifier(name)
            )
        )
        try:
            yield urlunsplit(url._replace(path=f"/{name}"))
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


@pytest.fixture
def postgresql_url() -> Iterator[str]:
    with isolated_postgresql_database() as url:
        yield url


class StaticProvider:
    def __init__(self, market: Market) -> None:
        self.market = market
        self.source = f"{market.value}-integration"

    def fetch(self) -> list[dict[str, str]]:
        if self.market is Market.TWSE:
            return [
                {"Date": "1150722", "Code": symbol, "ClosingPrice": "100"}
                for symbol in ("0050", "2027", "2330")
            ]
        return [
            {
                "Date": "1150722",
                "SecuritiesCompanyCode": symbol,
                "Close": "100",
            }
            for symbol in ("3293", "8299")
        ]


def test_sqlite_to_postgresql_and_operational_workflows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, postgresql_url: str
) -> None:
    sqlite_path = prepare_database(tmp_path / "source.db", seed=True)
    providers = (StaticProvider(Market.TWSE), StaticProvider(Market.TPEX))
    with compose_application(sqlite_path, providers=providers) as source:
        assert source.add_transaction is not None
        source.add_transaction.execute(
            AddTransactionCommand(
                symbol="0050",
                market="TWSE",
                transaction_type="buy",
                trade_date=date(2026, 7, 22),
                settlement_date=date(2026, 7, 22),
                quantity=Decimal("10"),
                price=Decimal("90"),
                fees=Decimal("0"),
                taxes=Decimal("0"),
                currency="TWD",
            )
        )
        source.update_portfolio.execute(date(2026, 7, 22))

    migration = MigrateDatabaseUseCase(
        f"sqlite:///{sqlite_path.as_posix()}", postgresql_url
    ).execute()
    assert migration.total_rows > 0

    monkeypatch.setenv("PAMS_DATABASE_URL", postgresql_url)
    from config import get_settings

    get_settings.cache_clear()
    try:
        with compose_application(providers=providers) as destination:
            assert destination.verify_system.execute().failed is False
            assert destination.add_transaction is not None
            destination.add_transaction.execute(
                AddTransactionCommand(
                    symbol="0050",
                    market="TWSE",
                    transaction_type="buy",
                    trade_date=date(2026, 7, 22),
                    settlement_date=date(2026, 7, 22),
                    quantity=Decimal("1"),
                    price=Decimal("100"),
                    fees=Decimal("0"),
                    taxes=Decimal("0"),
                    currency="TWD",
                )
            )
            rebuilt = destination.update_portfolio.execute(
                date(2026, 7, 22), force=True
            )
            assert rebuilt.totals is not None

        monkeypatch.setenv("PAMS_EMAIL_FROM", "sender@example.com")
        monkeypatch.setenv("PAMS_EMAIL_TO", "recipient@example.com")
        get_settings.cache_clear()
        with compose_daily_report(dry_run=True, providers=providers) as report_context:
            assert report_context.send_daily_report is not None
            report = report_context.send_daily_report.execute(
                date(2026, 7, 22), dry_run=True
            )
            assert report.status == "dry_run"
    finally:
        get_settings.cache_clear()


def test_postgresql_legacy_upgrade_and_runtime_does_not_repair(
    postgresql_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from config import get_settings

    monkeypatch.setenv("PAMS_DATABASE_URL", postgresql_url)
    get_settings.cache_clear()
    try:
        assert main(["db", "schema-status"]) == ExitCode.CONFIG_OR_DATABASE_ERROR
        assert "schema_uninitialized" in capsys.readouterr().err
        with psycopg.connect(postgresql_url) as conn:
            # v16 is structurally identical to v17 except for the broker gross column.
            for statement in POSTGRESQL_SCHEMA.replace(
                "    gross_amount TEXT,\n", ""
            ).split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute("INSERT INTO schema_version VALUES (16, 'legacy')")
            conn.execute(
                "INSERT INTO transactions (id,symbol,market,transaction_type,trade_date,settlement_date,"
                "quantity,price,fees,taxes,currency,created_at) VALUES "
                "('legacy','0050','TWSE','buy','2026-07-22','2026-07-22','10','90','1','0','TWD','legacy')"
            )
        assert main(["status"]) == ExitCode.CONFIG_OR_DATABASE_ERROR
        assert "schema_too_old" in capsys.readouterr().err
        with psycopg.connect(postgresql_url) as conn:
            assert conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone() == (16,)
            assert conn.execute(
                "SELECT COUNT(*) FROM information_schema.columns WHERE table_name='transactions' "
                "AND column_name='gross_amount'"
            ).fetchone() == (0,)
        with psycopg.connect(postgresql_url) as conn:
            conn.execute(
                """
                CREATE FUNCTION reject_schema_17() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'injected version write failure'; END; $$
                """
            )
            conn.execute(
                """
                CREATE TRIGGER reject_upgrade BEFORE INSERT ON schema_version
                FOR EACH ROW EXECUTE FUNCTION reject_schema_17()
                """
            )
        assert main(["db", "upgrade"]) == ExitCode.CONFIG_OR_DATABASE_ERROR
        assert "schema_change_failed" in capsys.readouterr().err
        with psycopg.connect(postgresql_url) as conn:
            assert conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone() == (16,)
            assert conn.execute(
                "SELECT quantity FROM transactions WHERE id='legacy'"
            ).fetchone() == ("10",)
            assert conn.execute(
                "SELECT COUNT(*) FROM information_schema.columns WHERE table_name='transactions' "
                "AND column_name='gross_amount'"
            ).fetchone() == (0,)
            conn.execute("DROP TRIGGER reject_upgrade ON schema_version")
        assert main(["db", "upgrade"]) == ExitCode.SUCCESS
        with psycopg.connect(postgresql_url) as conn:
            assert conn.execute(
                "SELECT id, quantity, price, fees, gross_amount FROM transactions"
            ).fetchall() == [("legacy", "10", "90", "1", None)]
            assert conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone() == (17,)
    finally:
        get_settings.cache_clear()


def test_runtime_under_postgresql_role_without_ddl(
    postgresql_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from config import get_settings

    providers = (StaticProvider(Market.TWSE), StaticProvider(Market.TPEX))
    monkeypatch.setenv("PAMS_DATABASE_URL", postgresql_url)
    monkeypatch.setenv("PAMS_EMAIL_FROM", "sender@example.com")
    monkeypatch.setenv("PAMS_EMAIL_TO", "recipient@example.com")
    get_settings.cache_clear()
    role = f"pams_runtime_{uuid4().hex}"
    name = sql.Identifier(role)
    admin = psycopg.connect(postgresql_url, autocommit=True)
    role_created = False
    try:
        assert main(["db", "init"]) == ExitCode.SUCCESS
        assert main(["db", "init"]) == ExitCode.SUCCESS
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(name))
        role_created = True
        admin.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(name))
        admin.execute(
            sql.SQL(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}"
            ).format(name)
        )

        admin.execute(
            sql.SQL("REVOKE INSERT, UPDATE, DELETE ON schema_version FROM {}").format(
                name
            )
        )

        def runtime_connection(url: str) -> PostgreSQLConnection:
            return PostgreSQLConnection(psycopg.connect(url, options=f"-c role={role}"))

        with psycopg.connect(postgresql_url, options=f"-c role={role}") as limited:
            assert limited.execute("SELECT current_user").fetchone() == (role,)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                limited.execute("CREATE TABLE public.ddl_probe (id integer)")
            limited.rollback()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                limited.execute(
                    "CREATE TABLE IF NOT EXISTS public.schema_version (version integer)"
                )
            limited.rollback()
        monkeypatch.setattr(
            database.provider, "initialize_postgresql_database", runtime_connection
        )
        monkeypatch.setattr(
            pams.cli,
            "compose_operations",
            lambda database, verbose: compose_operations(
                database, verbose=verbose, providers=providers
            ),
        )
        with compose_operations(providers=providers) as context:
            assert context.repositories is not None
            assert context.repositories.holdings.list_all() == []
            assert context.repositories.liabilities.list_all() == []

        assert main(["status"]) == ExitCode.SUCCESS
        with compose_ledger_operations(providers=providers) as entry:
            assert entry.add_transaction is not None
            buy = AddTransactionCommand(
                symbol="0050",
                market="TWSE",
                transaction_type="buy",
                trade_date=date(2026, 7, 22),
                settlement_date=date(2026, 7, 22),
                quantity=Decimal("10"),
                price=Decimal("90"),
                currency="TWD",
                fees=Decimal("0"),
                taxes=Decimal("0"),
            )
            entry.add_transaction.execute(buy, apply=False)
            assert entry.repositories.transactions.list_all() == []
            entry.add_transaction.execute(buy)
            entry.repositories.liabilities.upsert(
                Liability(
                    id="test-margin-account",
                    liability_type=LiabilityType.MARGIN_FINANCING,
                    principal=Decimal("0"),
                    currency=Currency.TWD,
                )
            )
            entry.add_transaction.execute(
                replace(buy, symbol="2330", financing_type="margin")
            )
            assert len(entry.repositories.margin_positions.list_all()) == 1
            assert len(entry.repositories.liabilities.list_all()) == 1
            assert {
                h.symbol: h.quantity for h in entry.repositories.holdings.list_all()
            } == {"0050": Decimal("10"), "2330": Decimal("10")}
        with compose_application(providers=providers) as app:
            assert app.update_portfolio.execute(date(2026, 7, 22)).totals is not None
            assert app.repositories.annual_pnl_snapshots.get_by_date(date(2026, 7, 22))
        assert main(["verify"]) == ExitCode.SUCCESS
        with compose_daily_report(dry_run=True, providers=providers) as report:
            assert (
                report.send_daily_report.execute(date(2026, 7, 22), dry_run=True).status
                == "dry_run"
            )
        import app as dashboard

        valuations = []
        monkeypatch.setattr(dashboard.st, "set_page_config", lambda **kwargs: None)
        monkeypatch.setattr(
            dashboard,
            "render_dashboard",
            lambda valuation, analytics: valuations.append(valuation.execute()),
        )
        dashboard.main([])
        assert len(valuations) == 1

        monkeypatch.setenv("PAMS_EMAIL_TRANSPORT", "smtp")
        monkeypatch.setenv("PAMS_SMTP_HOST", "example.invalid")
        monkeypatch.setenv("PAMS_SMTP_USERNAME", "test-only")
        monkeypatch.setenv("PAMS_SMTP_PASSWORD", "test-only")
        get_settings.cache_clear()
        sent = []

        class TestTransport:
            def __init__(self, *args: object) -> None:
                pass

            def send(self, envelope: EmailEnvelope) -> None:
                sent.append(envelope)

        monkeypatch.setattr(pams.composition, "SMTPEmailTransport", TestTransport)
        with compose_daily_report(providers=providers) as report:
            assert report.send_daily_report is not None
            # Market and mail tests use no external providers.
            monkeypatch.setattr(report.send_daily_report, "_dividend_events", None)
            assert report.send_daily_report.execute(date(2026, 7, 22)).status == "sent"
            assert (
                report.send_daily_report.execute(date(2026, 7, 22)).status
                == "already_sent"
            )
            assert len(sent) == 1
            assert (
                report.connection.execute(
                    "SELECT status FROM report_deliveries"
                ).fetchone()[0]
                == "SENT"
            )
    finally:
        if role_created:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(name))
            admin.execute(sql.SQL("DROP ROLE {}").format(name))
        admin.close()
        get_settings.cache_clear()


def test_postgresql_dividend_upsert_preserves_published_fields(
    postgresql_url: str,
) -> None:
    from domain import DividendEvent
    from repositories.postgresql import PostgreSQLDividendEventRepository

    with psycopg.connect(postgresql_url) as raw:
        raw.execute(POSTGRESQL_SCHEMA)
        repo = PostgreSQLDividendEventRepository(PostgreSQLConnection(raw))
        final = DividendEvent(
            source_event_id="synthetic-etf",
            symbol="0050",
            market=Market.TWSE,
            name="Synthetic ETF",
            dividend_year=2026,
            ex_dividend_date=date(2026, 12, 31),
            record_date=date(2027, 1, 5),
            payment_date=date(2027, 1, 15),
            cash_dividend_per_share=Decimal("1.2345"),
            source="synthetic official ETF feed",
        )
        partial = final.model_copy(
            update={
                "record_date": None,
                "cash_dividend_per_share": None,
                "payment_date": None,
            }
        )
        repo.upsert_many([final])
        repo.upsert_many([partial])
        repo.upsert_many([partial])
        (saved,) = repo.list_filtered()
        assert (
            saved.record_date,
            saved.payment_date,
            saved.cash_dividend_per_share,
        ) == (
            final.record_date,
            final.payment_date,
            final.cash_dividend_per_share,
        )


def test_postgresql_market_failure_has_one_notice_and_no_snapshot(
    postgresql_url: str,
) -> None:
    from market_data.exceptions import TemporaryProviderUnavailableError
    from pams.application import DailyReportSnapshotMissingError, SendDailyReportUseCase
    from pams.delivery import DailyEmailReportRenderer
    from repositories.provider import create_repositories

    class FailedUpdate:
        def execute(self, *, dry_run: bool, force: bool) -> None:
            raise TemporaryProviderUnavailableError("invalid JSON", provider="TPEx")

    class Mail:
        def __init__(self) -> None:
            self.subjects: list[str] = []

        def send(self, envelope: EmailEnvelope) -> None:
            self.subjects.append(envelope.subject)

    with psycopg.connect(postgresql_url) as raw:
        raw.execute(POSTGRESQL_SCHEMA)
        raw.commit()
        r = create_repositories("postgresql", PostgreSQLConnection(raw))
        transport = Mail()
        report = SendDailyReportUseCase(
            FailedUpdate(),
            r.daily_snapshots,
            r.position_snapshots,
            r.holdings,
            r.report_deliveries,
            DailyEmailReportRenderer(),
            transport,
            "sender@example.test",
            "recipient@example.test",
            today=lambda: date(2026, 12, 11),
            notify_failures=True,
        )
        for _ in range(2):
            with pytest.raises(DailyReportSnapshotMissingError):
                report.execute()
        assert transport.subjects == ["PAMS Daily Report failed - 2026-12-11"]
        assert raw.execute(
            "select report_type, status from report_deliveries"
        ).fetchall() == [("daily_portfolio:failure-notice", "SENT")]
        assert raw.execute("select count(*) from daily_snapshots").fetchone() == (0,)
        assert raw.execute("select count(*) from position_snapshots").fetchone() == (0,)
        assert raw.execute("select count(*) from annual_pnl_snapshots").fetchone() == (
            0,
        )
        assert raw.execute("select count(*) from price_quotes").fetchone() == (0,)
