"""Deployment permissions and logical backup tests on a disposable server."""

import os
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from time import perf_counter
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

import pams.composition
from config import get_settings
from database.preflight import (
    ALL_TABLES,
    CHECKER,
    DAILY_REPORT,
    DASHBOARD,
    RuntimeRoles,
    validate_deployment,
)
from database.provider import DatabaseAccessError, open_database
from domain import (
    Currency,
    FxRate,
    Holding,
    Liability,
    LiabilityType,
    Market,
    PriceQuote,
)
from market_data.dividends import RawDividendEvent
from pams.application import AddTransactionCommand, DuplicateTransactionError
from pams.application.backfill_fx import BackfillFxRatesUseCase
from pams.application.corporate_actions import AddCorporateActionCommand
from pams.application.send_daily_report import EmailEnvelope
from pams.composition import (
    compose_application,
    compose_daily_report,
    compose_ledger_operations,
    compose_operations,
)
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
                ("checker", CHECKER),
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
                names["dashboard"],
                names["report"],
                names["migration"],
                rls_mode="disabled",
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
            replace(
                buy,
                symbol="2330",
                financing_type="margin",
                margin_principal=Decimal("500"),
            )
        )
        assert len(repos.margin_positions.list_all()) == 1


def _enable_runtime_policies(
    owner: psycopg.Connection, roles: RuntimeRoles, checker: str
) -> None:
    clauses = {
        "SELECT": "USING (true)",
        "INSERT": "WITH CHECK (true)",
        "UPDATE": "USING (true) WITH CHECK (true)",
        "DELETE": "USING (true)",
    }
    for table in sorted(ALL_TABLES):
        relation = sql.Identifier("public", table)
        owner.execute(
            sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(relation)
        )
        for prefix, role, grants in (
            ("dashboard", roles.dashboard, DASHBOARD),
            ("report", roles.daily_report, DAILY_REPORT),
            ("checker", checker, CHECKER),
        ):
            for operation in grants.get(table, "").split():
                owner.execute(
                    sql.SQL("CREATE POLICY {} ON {} FOR {} TO {} {}").format(
                        sql.Identifier(f"{prefix}_{operation.lower()}"),
                        relation,
                        sql.SQL(operation),
                        sql.Identifier(role),
                        sql.SQL(clauses[operation]),
                    )
                )


@pytest.mark.parametrize("rls_enabled", [False, True], ids=["acl", "acl-and-rls"])
def test_least_privilege_roles_and_read_only_preflight(
    role_urls: tuple[RuntimeRoles, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    rls_enabled: bool,
) -> None:
    roles, urls = role_urls
    if rls_enabled:
        roles = replace(roles, rls_mode="enabled")
        with psycopg.connect(urls["migration"]) as owner:
            checker_name = urlsplit(urls["checker"]).username
            assert checker_name is not None
            _enable_runtime_policies(owner, roles, checker_name)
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
        ("checker", "DELETE FROM holdings"),
    ):
        with psycopg.connect(urls[key], autocommit=True) as conn:
            for statement in (
                "CREATE TABLE denied(id integer)",
                "ALTER TABLE holdings ADD COLUMN denied text",
                "DROP TABLE holdings",
                "CREATE INDEX denied ON holdings(symbol)",
                "TRUNCATE holdings",
                "ALTER TABLE holdings DISABLE ROW LEVEL SECURITY",
                "CREATE ROLE pams_denied_probe",
                "CREATE DATABASE pams_denied_probe",
                "ALTER ROLE pams_test CREATEDB",
                "INSERT INTO schema_version (version, applied_at) VALUES (999, 'probe')",
                "UPDATE schema_version SET version=17",
                "DELETE FROM schema_version",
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
            if rls_enabled:
                rate = FxRate(
                    base_currency=Currency.USD,
                    quote_currency=Currency.TWD,
                    rate_date=WHEN,
                    rate=Decimal("31.125"),
                    source="synthetic",
                )

                class FixedFx:
                    def fetch_between(self, *args: object) -> tuple[FxRate, ...]:
                        return (rate,)

                repo = app.repositories
                fx_update = BackfillFxRatesUseCase(
                    FixedFx(), repo.fx_rates, repo.market_data_uow, "isolated"
                )
                assert (
                    fx_update.execute(
                        Currency.USD, Currency.TWD, WHEN, WHEN, apply=True
                    ).inserted
                    == 1
                )
                assert (
                    repo.fx_rates.get_latest_on_or_before("USD", "TWD", WHEN).rate
                    == rate.rate
                )
                dividend = app.dividend_events
                assert dividend is not None
                monkeypatch.setattr(dividend, "payment_provider", None)
                monkeypatch.setattr(
                    dividend.provider,
                    "fetch",
                    lambda *args: (
                        RawDividendEvent(
                            "0050",
                            Market.TWSE,
                            "Synthetic",
                            "1150722",
                            "1.125",
                            "0",
                            "synthetic",
                        ),
                    ),
                )
                assert dividend.update().upserted == 1
                assert dividend.update().upserted == 1
                assert repo.dividend_events.list_filtered()[
                    0
                ].cash_dividend_per_share == Decimal("1.125")
            result = app.update_portfolio.execute(WHEN)
            assert result.totals is not None
            assert app.update_portfolio.execute(WHEN, force=True).totals is not None
            assert app.repositories.annual_pnl_snapshots.get_by_date(WHEN)
        _configure(monkeypatch, urls["dashboard"])
        with compose_operations(providers=PROVIDERS) as dashboard:
            assert dashboard.valuate_portfolio.execute().holdings
            assert dashboard.repositories.annual_pnl_snapshots.get_by_date(WHEN)
        _configure(monkeypatch, urls["report"])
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
            if rls_enabled:
                dividend = report.dividend_events
                assert dividend is not None
                monkeypatch.setattr(dividend, "payment_provider", None)
                monkeypatch.setattr(
                    dividend.provider,
                    "fetch",
                    lambda *args: (
                        RawDividendEvent(
                            "0050",
                            Market.TWSE,
                            "Synthetic",
                            "1150722",
                            "2.125",
                            "0",
                            "synthetic",
                        ),
                    ),
                )
            else:
                monkeypatch.setattr(report.send_daily_report, "_dividend_events", None)
            assert (
                report.send_daily_report.execute(WHEN, dry_run=True).status == "dry_run"
            )
            assert report.send_daily_report.execute(WHEN).status == "sent"
            assert report.send_daily_report.execute(WHEN).status == "already_sent"
            if rls_enabled:
                assert report.repositories.dividend_events.list_filtered()[
                    0
                ].cash_dividend_per_share == Decimal("2.125")
        assert len(sent) == 1
        if rls_enabled:
            _check_financial_read_access(urls)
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


def _check_financial_read_access(urls: dict[str, str]) -> None:
    with psycopg.connect(urls["checker"], autocommit=True) as checker:
        for statement in (
            "INSERT INTO holdings (id) VALUES ('probe')",
            "UPDATE holdings SET quantity = '0'",
            "DELETE FROM holdings",
            "TRUNCATE holdings",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as denied:
                checker.execute(statement)
            assert denied.value.sqlstate == "42501"

    def fingerprint(conn: psycopg.Connection, table: str) -> str:
        rows = conn.execute(
            sql.SQL("SELECT to_jsonb(t)::text FROM {} t ORDER BY 1").format(
                sql.Identifier(table)
            )
        ).fetchall()
        assert rows, table
        return sha256("\n".join(row[0] for row in rows).encode()).hexdigest()

    with (
        psycopg.connect(urls["checker"]) as checker,
        psycopg.connect(urls["migration"]) as owner,
    ):
        checker.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        owner.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        assert {table: fingerprint(checker, table) for table in CHECKER} == {
            table: fingerprint(owner, table) for table in CHECKER
        }
        assert checker.execute("SELECT count(*) FROM transactions").fetchone() == (2,)
        assert checker.execute("SELECT count(*) FROM holdings").fetchone() == (2,)
        assert checker.execute(
            "SELECT principal::numeric FROM margin_financing_positions"
        ).fetchone() == (Decimal("500"),)
        assert checker.execute(
            "SELECT principal::numeric FROM liabilities"
        ).fetchone() == (Decimal("500"),)
        assert checker.execute("SELECT status FROM report_deliveries").fetchone() == (
            "SENT",
        )
        assert (
            checker.execute(
                """SELECT d.total_unrealized_pnl::numeric = a.unrealized_pnl::numeric
            FROM daily_snapshots d JOIN annual_pnl_snapshots a USING (snapshot_date)"""
            ).fetchone()
            == (True,)
        )


@pytest.mark.parametrize(
    ("mutation", "issue"),
    [
        (
            "ALTER POLICY dashboard_insert ON transactions TO PUBLIC",
            "unexpected RLS policy",
        ),
        (
            "DROP POLICY dashboard_insert ON transactions; CREATE POLICY dashboard_insert ON transactions FOR SELECT TO PUBLIC USING (true)",
            "missing RLS INSERT",
        ),
        ("ALTER TABLE transactions FORCE ROW LEVEL SECURITY", "expected enabled"),
        ("ALTER TABLE transactions DISABLE ROW LEVEL SECURITY", "expected enabled"),
    ],
)
def test_preflight_rejects_rls_configuration_drift(
    role_urls: tuple[RuntimeRoles, dict[str, str]], mutation: str, issue: str
) -> None:
    roles, urls = role_urls
    checker_name = urlsplit(urls["checker"]).username
    assert checker_name is not None
    with psycopg.connect(urls["migration"]) as owner:
        _enable_runtime_policies(owner, roles, checker_name)
        owner.execute(mutation)
    checker = open_database(urls["checker"])
    with closing(checker.connection):
        checker.connection.execute("BEGIN READ ONLY")
        with pytest.raises(DatabaseAccessError, match=issue):
            validate_deployment(checker, replace(roles, rls_mode="enabled"))


def test_inherited_policy_does_not_satisfy_direct_runtime_contract(
    role_urls: tuple[RuntimeRoles, dict[str, str]], postgresql_url: str
) -> None:
    roles, urls = role_urls
    checker_name = urlsplit(urls["checker"]).username
    assert checker_name is not None
    with psycopg.connect(urls["migration"]) as owner:
        _enable_runtime_policies(owner, roles, checker_name)
        owner.execute(
            sql.SQL("ALTER POLICY dashboard_select ON transactions TO {}").format(
                sql.Identifier(roles.daily_report)
            )
        )
    with psycopg.connect(postgresql_url) as admin:
        admin.execute(
            sql.SQL("GRANT {} TO {} WITH INHERIT TRUE").format(
                sql.Identifier(roles.daily_report), sql.Identifier(roles.dashboard)
            )
        )
    with psycopg.connect(urls["dashboard"]) as runtime:
        assert runtime.execute(
            "SELECT pg_has_role(current_user, %s, 'USAGE')", (roles.daily_report,)
        ).fetchone() == (True,)
    checker = open_database(urls["checker"])
    with closing(checker.connection):
        checker.connection.execute("BEGIN READ ONLY")
        with pytest.raises(DatabaseAccessError) as denied:
            validate_deployment(checker, replace(roles, rls_mode="enabled"))
        assert "elevated attributes, ownership, membership" in str(denied.value)
        assert f"{roles.dashboard}: missing RLS SELECT policy on transactions" in str(
            denied.value
        )
        assert (
            f"{roles.daily_report}: duplicate RLS SELECT policy on transactions"
            in str(denied.value)
        )


def test_report_role_global_refresh_persists_fx(
    role_urls: tuple[RuntimeRoles, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    roles, urls = role_urls
    checker_name = urlsplit(urls["checker"]).username
    assert checker_name is not None
    with psycopg.connect(urls["migration"]) as owner:
        _enable_runtime_policies(owner, roles, checker_name)
    rate = FxRate(
        base_currency=Currency.USD,
        quote_currency=Currency.TWD,
        rate_date=WHEN,
        rate=Decimal("31.125"),
        source="synthetic",
    )

    class FixedFx:
        source = "synthetic"

        def fetch(self, base: Currency, quote: Currency, report_date: date) -> FxRate:
            assert (base, quote, report_date) == (Currency.USD, Currency.TWD, WHEN)
            return rate

    class FixedUSQuotes:
        source = "synthetic"

        def fetch(
            self, symbols: tuple[str, ...], report_date: date
        ) -> tuple[PriceQuote, ...]:
            return tuple(
                PriceQuote(
                    symbol=symbol,
                    market=Market.US,
                    trade_date=report_date,
                    currency=Currency.USD,
                    close_price=Decimal("10.125"),
                    source=self.source,
                )
                for symbol in symbols
            )

    try:
        _configure(monkeypatch, urls["dashboard"])
        with compose_ledger_operations(providers=PROVIDERS) as dashboard:
            dashboard.add_transaction.execute(
                AddTransactionCommand(
                    symbol="AAPL",
                    market="US",
                    transaction_type="buy",
                    trade_date=WHEN,
                    quantity=Decimal("2"),
                    price=Decimal("10"),
                    fees=Decimal("0"),
                    taxes=Decimal("0"),
                    currency="USD",
                )
            )
        monkeypatch.setenv("PAMS_US_MARKET_DATA_PROVIDER", "alphavantage")
        monkeypatch.setenv("PAMS_FX_PROVIDER", "alphavantage")
        monkeypatch.setenv("PAMS_ALPHA_VANTAGE_API_KEY", "synthetic")
        monkeypatch.setattr(
            pams.composition,
            "AlphaVantageUSMarketDataProvider",
            lambda *args, **kwargs: FixedUSQuotes(),
        )
        monkeypatch.setattr(
            pams.composition,
            "AlphaVantageFXRateProvider",
            lambda *args, **kwargs: FixedFx(),
        )
        _configure(monkeypatch, urls["report"])
        with compose_application(providers=PROVIDERS) as report:
            assert report.update_portfolio.execute(WHEN).totals is not None
            rate = rate.model_copy(update={"rate": Decimal("32.125")})
            assert report.update_portfolio.execute(WHEN, force=True).totals is not None
            repos = report.repositories
            assert repos.fx_rates.get_latest_on_or_before(
                "USD", "TWD", WHEN
            ).rate == Decimal("32.125")
            assert repos.price_quotes.get_latest("AAPL", "US").close_price == Decimal(
                "10.125"
            )
            assert len(repos.position_snapshots.list_by_date(WHEN)) == 1
            assert repos.annual_pnl_snapshots.get_by_date(WHEN) is not None
    finally:
        get_settings.cache_clear()


def test_cash_and_margin_sales_with_rls(
    role_urls: tuple[RuntimeRoles, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    roles, urls = role_urls
    checker = urlsplit(urls["checker"]).username
    assert checker is not None
    with psycopg.connect(urls["migration"]) as owner:
        _enable_runtime_policies(owner, roles, checker)
    try:
        _populate(monkeypatch, urls["dashboard"])
        with compose_ledger_operations(providers=PROVIDERS) as app:
            sale = AddTransactionCommand(
                symbol="0050",
                market="TWSE",
                transaction_type="sell",
                trade_date=date(2026, 7, 23),
                quantity=Decimal("1"),
                price=Decimal("100.125"),
                fees=Decimal("1.25"),
                taxes=Decimal("0.5"),
                currency="TWD",
                broker_order="synthetic-cash-sale",
            )
            cash = app.add_transaction.execute(sale)
            assert (cash.fees, cash.taxes) == (sale.fees, sale.taxes)
            with pytest.raises(DuplicateTransactionError):
                app.add_transaction.execute(sale)
            app.add_transaction.execute(
                replace(
                    sale,
                    symbol="2330",
                    financing_type="margin",
                    broker_order="synthetic-margin-sale",
                    margin_principal_repayment=Decimal("10"),
                    actual_margin_interest=Decimal("1.125"),
                    interest_source="synthetic",
                )
            )
            repos = app.repositories
            assert len(repos.transactions.list_all()) == 4
            assert sorted(h.quantity for h in repos.holdings.list_all()) == [9, 9]
            assert repos.margin_positions.list_all()[0].financed_quantity == 9
            assert (
                app.add_corporate_action.execute(
                    AddCorporateActionCommand(
                        "0050", Market.TWSE, WHEN, Decimal("2"), "synthetic"
                    )
                ).symbol
                == "0050"
            )
            added = app.watchlist.add("2027", "TWSE", notes="keep")
            assert added.notes == "keep"
            changed = app.watchlist.update("2027", target_price=Decimal("42.125"))
            assert changed.target_price == Decimal("42.125") and changed.notes == "keep"
            assert app.watchlist.show("2027") == changed
            app.watchlist.remove("2027")
            assert not app.watchlist.list()
    finally:
        get_settings.cache_clear()


def test_watchlist_update_with_column_grants_and_update_of_trigger(
    role_urls: tuple[RuntimeRoles, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    roles, urls = role_urls
    checker = urlsplit(urls["checker"]).username
    assert checker is not None
    dashboard = sql.Identifier(roles.dashboard)
    with psycopg.connect(urls["migration"]) as owner:
        _enable_runtime_policies(owner, roles, checker)
        owner.execute(sql.SQL("REVOKE UPDATE ON watchlist FROM {}").format(dashboard))
        owner.execute(
            sql.SQL("GRANT UPDATE (target_price, notes) ON watchlist TO {}").format(
                dashboard
            )
        )
        owner.execute(
            """CREATE FUNCTION reject_watchlist_name_update() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'display_name targeted'; END; $$"""
        )
        owner.execute(
            """CREATE TRIGGER watchlist_name_probe BEFORE UPDATE OF display_name ON watchlist
            FOR EACH ROW EXECUTE FUNCTION reject_watchlist_name_update()"""
        )
    try:
        _configure(monkeypatch, urls["dashboard"])
        with compose_ledger_operations(providers=PROVIDERS) as app:
            watchlist = app.watchlist
            assert watchlist is not None
            watchlist.add("2027", "TWSE", display_name="Original", notes="keep")
            updated = watchlist.update("2027", target_price=Decimal("0"))
            assert (updated.target_price, updated.notes, updated.display_name) == (
                0,
                "keep",
                "Original",
            )
            updated = watchlist.update("2027", target_price=Decimal("42.125"), notes="")
            assert (updated.target_price, updated.notes, updated.display_name) == (
                Decimal("42.125"),
                "",
                "Original",
            )
        with psycopg.connect(urls["dashboard"], autocommit=True) as runtime:
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as denied:
                runtime.execute(
                    "UPDATE watchlist SET target_price='1', display_name=display_name"
                )
            assert denied.value.sqlstate == "42501"
        with psycopg.connect(urls["migration"], autocommit=True) as owner:
            with pytest.raises(
                psycopg.errors.RaiseException, match="display_name targeted"
            ) as triggered:
                owner.execute("UPDATE watchlist SET display_name=display_name")
            assert triggered.value.sqlstate == "P0001"
    finally:
        get_settings.cache_clear()


def test_rls_default_deny_force_and_policy_membership(
    role_urls: tuple[RuntimeRoles, dict[str, str]], postgresql_url: str
) -> None:
    roles, urls = role_urls
    dashboard = sql.Identifier(roles.dashboard)
    with psycopg.connect(urls["migration"], autocommit=True) as owner:
        owner.execute("CREATE TABLE rls_probe (id integer PRIMARY KEY)")
        owner.execute("INSERT INTO rls_probe VALUES (1), (2)")
        owner.execute("ALTER TABLE rls_probe ENABLE ROW LEVEL SECURITY")
        owner.execute(
            sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON rls_probe TO {}").format(
                dashboard
            )
        )
        with psycopg.connect(urls["dashboard"], autocommit=True) as runtime:
            assert runtime.execute("SELECT id FROM rls_probe").fetchall() == []
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as denied:
                runtime.execute("INSERT INTO rls_probe VALUES (3)")
            assert denied.value.sqlstate == "42501"
            assert owner.execute("SELECT count(*) FROM rls_probe").fetchone() == (2,)
            owner.execute("ALTER TABLE rls_probe FORCE ROW LEVEL SECURITY")
            assert owner.execute("SELECT count(*) FROM rls_probe").fetchone() == (0,)
            with psycopg.connect(postgresql_url) as provisioning:
                assert provisioning.execute(
                    "SELECT count(*) FROM rls_probe"
                ).fetchone() == (2,)
            for operation, condition in (
                ("SELECT", "USING (id = 1)"),
                ("INSERT", "WITH CHECK (id = 1)"),
                ("UPDATE", "USING (id = 1) WITH CHECK (id = 1)"),
                ("DELETE", "USING (id = 1)"),
            ):
                owner.execute(
                    sql.SQL("CREATE POLICY {} ON rls_probe FOR {} TO {} {}").format(
                        sql.Identifier(operation.lower()),
                        sql.SQL(operation),
                        dashboard,
                        sql.SQL(condition),
                    )
                )
            assert runtime.execute("SELECT id FROM rls_probe").fetchall() == [(1,)]
            assert (
                runtime.execute("UPDATE rls_probe SET id = 3 WHERE id = 2").rowcount
                == 0
            )
            assert runtime.execute("DELETE FROM rls_probe WHERE id = 2").rowcount == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as denied:
                runtime.execute("UPDATE rls_probe SET id = 3 WHERE id = 1")
            assert denied.value.sqlstate == "42501"
            assert runtime.execute("DELETE FROM rls_probe WHERE id = 1").rowcount == 1
            runtime.execute("INSERT INTO rls_probe VALUES (1)")
            member = sql.Identifier(roles.daily_report)
            with psycopg.connect(postgresql_url, autocommit=True) as provisioning:
                provisioning.execute(
                    sql.SQL("GRANT {} TO {} WITH INHERIT TRUE").format(
                        dashboard, member
                    )
                )
            with psycopg.connect(urls["report"]) as inherited:
                assert inherited.execute("SELECT id FROM rls_probe").fetchall() == [
                    (1,)
                ]
            print(
                "RLS: default deny and WITH CHECK returned 42501; owner, FORCE and policy inheritance verified"
            )


def test_runtime_cannot_execute_ungranted_security_definer(
    role_urls: tuple[RuntimeRoles, dict[str, str]],
) -> None:
    _, urls = role_urls
    with psycopg.connect(urls["migration"]) as owner:
        owner.execute(
            """CREATE FUNCTION public.pams_private_probe() RETURNS integer
               LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog
               AS 'SELECT count(*)::integer FROM public.schema_version'"""
        )
        owner.execute(
            "REVOKE EXECUTE ON FUNCTION public.pams_private_probe() FROM PUBLIC"
        )
    for key in ("dashboard", "report", "checker"):
        with psycopg.connect(urls[key]) as runtime:
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as denied:
                runtime.execute("SELECT public.pams_private_probe()")
            assert denied.value.sqlstate == "42501"
    print("Restricted SECURITY DEFINER EXECUTE denied to all three roles (42501)")


def test_hosted_public_temp_and_missing_policy_are_distinct(
    role_urls: tuple[RuntimeRoles, dict[str, str]], postgresql_url: str
) -> None:
    roles, urls = role_urls
    checker_name = urlsplit(urls["checker"]).username
    assert checker_name is not None
    with psycopg.connect(urls["migration"]) as owner:
        _enable_runtime_policies(owner, roles, checker_name)
        owner.execute("DROP POLICY dashboard_insert ON transactions")
    roles = replace(roles, rls_mode="enabled")
    checker = open_database(urls["checker"])
    with closing(checker.connection):
        checker.connection.execute("BEGIN READ ONLY")
        with pytest.raises(
            DatabaseAccessError, match="missing RLS INSERT policy on transactions"
        ):
            validate_deployment(checker, roles)
    with psycopg.connect(urls["dashboard"], autocommit=True) as runtime:
        with pytest.raises(psycopg.errors.InsufficientPrivilege) as denied:
            runtime.execute("INSERT INTO transactions (id) VALUES ('probe')")
        assert denied.value.sqlstate == "42501"
    with psycopg.connect(postgresql_url) as provisioning:
        provisioning.execute(
            sql.SQL("GRANT TEMPORARY ON DATABASE {} TO PUBLIC").format(
                sql.Identifier(urlsplit(postgresql_url).path[1:])
            )
        )
    with psycopg.connect(urls["dashboard"], autocommit=True) as runtime:
        runtime.execute("CREATE TEMP TABLE probe (id integer)")
    checker = open_database(urls["checker"])
    with closing(checker.connection):
        checker.connection.execute("BEGIN READ ONLY")
        with pytest.raises(DatabaseAccessError, match="CREATE/TEMP privilege"):
            validate_deployment(checker, roles)
    print("Missing policy rejects actual INSERT (42501); PUBLIC TEMP fails preflight")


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
        archive = tmp_path / "synthetic.dump"
        start = perf_counter()
        with archive.open("wb") as output:
            subprocess.run(
                docker(
                    container,
                    "pg_dump",
                    "-U",
                    "pams_test",
                    "-Fc",
                    "--no-owner",
                    "--no-acl",
                    "-d",
                    urlsplit(postgresql_url).path[1:],
                ),
                stdout=output,
                check=True,
            )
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
