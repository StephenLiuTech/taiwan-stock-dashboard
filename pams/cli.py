"""Argument parsing and command routing for PAMS."""

import argparse
import os
import sqlite3
import sys
import traceback
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from enum import IntEnum
from pathlib import Path

from dotenv import load_dotenv

from config import get_settings
from config.yaml_loader import ConfigurationError
from core.constants import PROJECT_ROOT
from database.preflight import RuntimeRoles, validate_deployment
from database.provider import (
    database_url_for_override,
    open_database,
    redact_database_url,
)
from domain import Currency, Market
from market_data import (
    ProviderDataError,
    SourceDateError,
    SuspendedSecurityError,
    SymbolNotFoundError,
)
from pams import __version__
from pams.analytics_reporting import (
    analytics_error_message,
    format_portfolio_analytics,
)
from pams.annual_pnl_reporting import (
    format_annual_history,
    format_annual_summary,
    format_realized_sales,
)
from pams.application import (
    AddCorporateActionCommand,
    AddTransactionCommand,
    AnalyticsDataUnavailableError,
    AnalyticsRepositoryError,
    BootstrapImportError,
    BrokerActualInterestError,
    CorporateActionError,
    DailyReportDeliveryError,
    DailyReportSnapshotMissingError,
    DatabaseMigrationError,
    DividendEventError,
    HoldingQueryError,
    InvalidAnalyticsPeriodError,
    PortfolioAnalyticsError,
    RecordBrokerActualInterestCommand,
    StockNetEquityImportError,
    ValuationDataUnavailableError,
    ValuationRepositoryError,
    WatchlistError,
)
from pams.application.send_daily_report import taipei_today
from pams.brokerage.reporting import format_apply_plan, format_reconciliation
from pams.composition import (
    compose_application,
    compose_bootstrap_import,
    compose_broker_actual_interest,
    compose_daily_report,
    compose_database_migration,
    compose_demo_data,
    compose_email_authorization,
    compose_fx_backfill,
    compose_ledger_operations,
    compose_operations,
    compose_stock_net_equity_import,
    selected_email_transport,
)
from pams.reporting import (
    DailyReportBuilder,
    HtmlReportRenderer,
    MarkdownReportRenderer,
    format_bootstrap_import_preview,
    format_demo_data_report,
    format_holding_change_plan,
    format_holding_change_plan_json,
    format_holding_detail,
    format_holdings_list,
    format_human_report,
    format_json_report,
    format_portfolio_valuation,
    format_status_report,
    format_transaction_list,
    format_transaction_record,
    format_verification_report,
)
from services import DuplicateSnapshotError


class ExitCode(IntEnum):
    """Stable process exit-code policy."""

    SUCCESS = 0
    INTERNAL_ERROR = 1
    CLI_ERROR = 2
    PROVIDER_ERROR = 3
    SOURCE_DATE_ERROR = 4
    SECURITY_ERROR = 5
    DUPLICATE_SNAPSHOT = 6
    CONFIG_OR_DATABASE_ERROR = 7
    VERIFICATION_FAILED = 8


def parse_iso_date(value: str) -> date:
    """Parse an exact ISO calendar date for argparse."""
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD") from error
    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD")
    return parsed


def parse_decimal(value: str) -> Decimal:
    """Parse an exact base-10 CLI value without binary floating point."""
    try:
        return Decimal(value)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError("value must be a decimal number") from error


def parse_currency_pair(value: str) -> tuple[Currency, Currency]:
    """Parse one slash-delimited ISO currency pair."""
    parts = value.strip().upper().split("/")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError("currency pair must use BASE/QUOTE")
    try:
        base, quote = (Currency(item) for item in parts)
    except ValueError as error:
        raise argparse.ArgumentTypeError("unsupported currency pair") from error
    if base is quote:
        raise argparse.ArgumentTypeError("currency pair currencies must differ")
    return base, quote


def build_parser() -> argparse.ArgumentParser:
    """Build the PAMS command parser without side effects."""
    parser = argparse.ArgumentParser(prog="pams")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    update = commands.add_parser("update", help="fetch and value official market data")
    update.add_argument("--date", type=parse_iso_date)
    update.add_argument("--database", type=Path)
    update.add_argument("--dry-run", action="store_true")
    update.add_argument("--force", action="store_true")
    update.add_argument("--json", action="store_true", dest="json_output")
    update.add_argument("--verbose", action="store_true")
    demo = commands.add_parser("demo-data", help="create an isolated demo database")
    demo.add_argument(
        "--database", type=Path, default=PROJECT_ROOT / "data" / "pams_demo.db"
    )
    demo.add_argument("--verbose", action="store_true")
    migrate = commands.add_parser(
        "migrate", help="migrate configured SQLite data to PostgreSQL"
    )
    migrate.add_argument("--verbose", action="store_true")
    db = commands.add_parser("db", help="inspect or explicitly manage database schema")
    schema_commands = db.add_subparsers(dest="db_command", required=True)
    for name, help_text in (
        ("schema-status", "check schema compatibility without writes"),
        ("init", "initialize an empty database without seed data"),
        ("upgrade", "upgrade an existing database schema"),
    ):
        schema = schema_commands.add_parser(name, help=help_text)
        schema.add_argument("--database", type=Path)
    preflight = schema_commands.add_parser(
        "preflight", help="check deployment schema and runtime privileges"
    )
    preflight.add_argument("--database", type=Path)
    preflight.add_argument("--dashboard-role")
    preflight.add_argument("--daily-report-role")
    preflight.add_argument("--migration-role")
    fx = commands.add_parser("fx", help="manage persisted foreign-exchange rates")
    fx_commands = fx.add_subparsers(dest="fx_command", required=True)
    fx_backfill = fx_commands.add_parser(
        "backfill", help="fetch a bounded range of historical daily FX rates"
    )
    fx_backfill.add_argument("--pair", required=True, type=parse_currency_pair)
    fx_backfill.add_argument(
        "--from", dest="start_date", required=True, type=parse_iso_date
    )
    fx_backfill.add_argument(
        "--to", dest="end_date", required=True, type=parse_iso_date
    )
    fx_mode = fx_backfill.add_mutually_exclusive_group(required=True)
    fx_mode.add_argument("--dry-run", action="store_true")
    fx_mode.add_argument("--apply", action="store_true")
    fx_backfill.add_argument("--database", type=Path)
    fx_backfill.add_argument("--verbose", action="store_true")
    stock_equity = commands.add_parser(
        "stock-net-equity", help="manage isolated historical Stock Net Equity"
    )
    stock_equity_commands = stock_equity.add_subparsers(
        dest="stock_net_equity_command", required=True
    )
    stock_equity_import = stock_equity_commands.add_parser(
        "import", help="preview or apply the approved Stock Net Equity workbook"
    )
    stock_equity_import.add_argument("--source", required=True, type=Path)
    stock_equity_mode = stock_equity_import.add_mutually_exclusive_group()
    stock_equity_mode.add_argument("--dry-run", action="store_true")
    stock_equity_mode.add_argument("--apply", action="store_true")
    stock_equity_import.add_argument("--database", type=Path)
    stock_equity_import.add_argument("--verbose", action="store_true")
    broker = commands.add_parser(
        "broker", help="reconcile brokerage statements without database writes"
    )
    broker_commands = broker.add_subparsers(dest="broker_command", required=True)
    broker_reconcile = broker_commands.add_parser(
        "reconcile", help="compare a brokerage CSV with the PAMS ledger"
    )
    broker_reconcile.add_argument("source", type=Path)
    broker_reconcile.add_argument("--from", dest="start_date", type=parse_iso_date)
    broker_reconcile.add_argument("--to", dest="end_date", type=parse_iso_date)
    broker_reconcile.add_argument("--json", action="store_true", dest="json_output")
    broker_reconcile.add_argument("--database", type=Path)
    broker_reconcile.add_argument("--verbose", action="store_true")
    broker_import = broker_commands.add_parser(
        "import", help="plan or atomically apply safe NEW brokerage rows"
    )
    broker_import.add_argument("source", type=Path)
    broker_import.add_argument("--from", dest="start_date", type=parse_iso_date)
    broker_import.add_argument("--to", dest="end_date", type=parse_iso_date)
    broker_mode = broker_import.add_mutually_exclusive_group(required=True)
    broker_mode.add_argument("--dry-run", action="store_true")
    broker_mode.add_argument("--apply", action="store_true")
    broker_import.add_argument("--json", action="store_true", dest="json_output")
    broker_import.add_argument("--database", type=Path)
    broker_import.add_argument("--verbose", action="store_true")
    holdings = commands.add_parser("holdings", help="manage projected holdings")
    holding_commands = holdings.add_subparsers(dest="holdings_command", required=True)
    rebuild = holding_commands.add_parser(
        "rebuild", help="preview or apply transaction-derived holdings"
    )
    mode = rebuild.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    rebuild.add_argument("--allow-unmatched", action="store_true")
    rebuild.add_argument("--json", action="store_true", dest="json_output")
    rebuild.add_argument("--database", type=Path)
    rebuild.add_argument("--verbose", action="store_true")
    holdings_list = holding_commands.add_parser(
        "list", help="list active transaction-derived holdings"
    )
    holdings_list.add_argument("--database", type=Path)
    holdings_list.add_argument("--as-of", type=parse_iso_date)
    holdings_list.add_argument("--verbose", action="store_true")
    holdings_show = holding_commands.add_parser(
        "show", help="show one active transaction-derived holding"
    )
    holdings_show.add_argument("symbol")
    holdings_show.add_argument("--as-of", type=parse_iso_date)
    holdings_show.add_argument("--database", type=Path)
    holdings_show.add_argument("--verbose", action="store_true")

    transaction = commands.add_parser(
        "transaction", help="record and list transactions"
    )
    transaction_commands = transaction.add_subparsers(
        dest="transaction_command", required=True
    )
    add = transaction_commands.add_parser("add", help="record one transaction")
    add.add_argument("--id", dest="transaction_id")
    add.add_argument("--symbol", required=True)
    add.add_argument("--market", required=True, choices=("TWSE", "TPEX", "US"))
    add.add_argument("--type", required=True, choices=("buy", "sell"))
    add.add_argument("--trade-date", required=True, type=parse_iso_date)
    add.add_argument(
        "--settlement-date",
        type=parse_iso_date,
        help="settlement date (defaults to trade date)",
    )
    add.add_argument("--quantity", required=True, type=parse_decimal)
    add.add_argument("--price", required=True, type=parse_decimal)
    add.add_argument("--fees", type=parse_decimal, default=Decimal("0"))
    add.add_argument("--taxes", type=parse_decimal, default=Decimal("0"))
    add.add_argument("--currency", default="TWD", choices=("TWD", "USD"))
    add.add_argument(
        "--financing",
        choices=("margin",),
        help="finance a Taiwan BUY using the configured margin ratio",
    )
    add.add_argument(
        "--margin-principal",
        type=parse_decimal,
        help="broker-confirmed principal for a margin BUY",
    )
    add.add_argument(
        "--margin-principal-repayment",
        type=parse_decimal,
        help="broker-confirmed principal repayment for a margin SELL",
    )
    add.add_argument(
        "--actual-margin-interest",
        type=parse_decimal,
        help="broker-confirmed actual interest for a margin SELL",
    )
    add.add_argument(
        "--interest-source",
        help="source description for broker-confirmed actual margin interest",
    )
    add.add_argument("--notes")
    add.add_argument("--broker-order")
    add_mode = add.add_mutually_exclusive_group()
    add_mode.add_argument(
        "--dry-run", action="store_true", help="validate without writing"
    )
    add_mode.add_argument("--apply", action="store_true", help="write atomically")
    add.add_argument("--database", type=Path)
    add.add_argument("--verbose", action="store_true")
    listing = transaction_commands.add_parser("list", help="list transactions")
    listing.add_argument("--symbol")
    listing.add_argument("--from-date", type=parse_iso_date)
    listing.add_argument("--to-date", type=parse_iso_date)
    listing.add_argument("--json", action="store_true", dest="json_output")
    listing.add_argument("--database", type=Path)
    listing.add_argument("--verbose", action="store_true")
    bootstrap_import = transaction_commands.add_parser(
        "bootstrap-import", help="reconcile a broker statement bootstrap import"
    )
    bootstrap_import.add_argument(
        "--source",
        type=Path,
        default=PROJECT_ROOT / "data" / "imports" / "證券對帳單20260804102537.csv",
    )
    bootstrap_mode = bootstrap_import.add_mutually_exclusive_group(required=True)
    bootstrap_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and reconcile without writing the database",
    )
    bootstrap_mode.add_argument(
        "--apply", action="store_true", help="atomically apply the reconciled import"
    )
    bootstrap_import.add_argument(
        "--targets",
        type=Path,
        default=PROJECT_ROOT / "data" / "imports" / "bootstrap-targets.csv",
    )
    bootstrap_import.add_argument("--database", type=Path)
    bootstrap_import.add_argument("--verbose", action="store_true")
    bootstrap_import.add_argument(
        "--yes",
        action="store_true",
        help="confirm a non-interactive production apply",
    )
    corporate_action = commands.add_parser(
        "corporate-action", help="record non-cash quantity conversions"
    )
    corporate_commands = corporate_action.add_subparsers(
        dest="corporate_action_command", required=True
    )
    corporate_add = corporate_commands.add_parser(
        "add", help="record a split or reverse split"
    )
    corporate_add.add_argument("--symbol", required=True)
    corporate_add.add_argument(
        "--market", required=True, choices=("TWSE", "TPEX", "US")
    )
    corporate_add.add_argument("--effective-date", required=True, type=parse_iso_date)
    corporate_add.add_argument("--ratio", required=True, type=parse_decimal)
    corporate_add.add_argument("--source", required=True)
    corporate_add.add_argument("--reference")
    corporate_add.add_argument("--notes")
    corporate_add.add_argument("--database", type=Path)
    corporate_add.add_argument("--verbose", action="store_true")
    watchlist = commands.add_parser("watchlist", help="manage watchlist entries")
    watchlist_commands = watchlist.add_subparsers(
        dest="watchlist_command", required=True
    )
    watchlist_add = watchlist_commands.add_parser("add", help="add one instrument")
    watchlist_add.add_argument("symbol")
    watchlist_add.add_argument(
        "--market", required=True, choices=("TWSE", "TPEX", "US")
    )
    watchlist_add.add_argument("--name")
    watchlist_add.add_argument("--target-price", type=parse_decimal)
    watchlist_add.add_argument("--buy-below", type=parse_decimal)
    watchlist_add.add_argument("--notes")
    watchlist_add.add_argument("--database", type=Path)
    watchlist_add.add_argument("--verbose", action="store_true")
    for command_name in ("list", "show", "remove"):
        command = watchlist_commands.add_parser(command_name)
        if command_name != "list":
            command.add_argument("symbol")
        command.add_argument("--database", type=Path)
        command.add_argument("--verbose", action="store_true")
    dividend = commands.add_parser("dividend", help="manage official dividend events")
    dividend_commands = dividend.add_subparsers(dest="dividend_command", required=True)
    dividend_update = dividend_commands.add_parser(
        "update", help="fetch official events for current holdings"
    )
    dividend_update.add_argument("--market", choices=("TWSE", "TPEX"))
    dividend_update.add_argument("--from", dest="start_date", type=parse_iso_date)
    dividend_update.add_argument("--to", dest="end_date", type=parse_iso_date)
    for command_name in ("list", "show"):
        command = dividend_commands.add_parser(command_name)
        if command_name == "show":
            command.add_argument("symbol")
            command.add_argument("--year", type=int)
        else:
            command.add_argument("--from", dest="start_date", type=parse_iso_date)
            command.add_argument("--to", dest="end_date", type=parse_iso_date)
            command.add_argument(
                "--scope",
                choices=("current_year", "next_90_days", "all"),
                default="current_year",
            )
        command.add_argument("--database", type=Path)
        command.add_argument("--verbose", action="store_true")
    dividend_update.add_argument("--database", type=Path)
    dividend_update.add_argument("--verbose", action="store_true")
    portfolio = commands.add_parser("portfolio", help="query portfolio values")
    portfolio_commands = portfolio.add_subparsers(
        dest="portfolio_command", required=True
    )
    valuate = portfolio_commands.add_parser(
        "valuate", help="value holdings with latest persisted quotes"
    )
    valuate.add_argument("--json", action="store_true", dest="json_output")
    valuate.add_argument("--database", type=Path)
    valuate.add_argument("--verbose", action="store_true")
    report = commands.add_parser(
        "report", help="confirm today's send or generate a local report"
    )
    report.add_argument(
        "--config", type=Path, help="protected dotenv file for manual delivery"
    )
    report_commands = report.add_subparsers(dest="report_command")
    generate = report_commands.add_parser(
        "generate", help="generate a daily portfolio report"
    )
    generate.add_argument("--html", action="store_true")
    generate.add_argument("--output", type=Path)
    generate.add_argument("--from", dest="start_date", type=parse_iso_date)
    generate.add_argument("--to", dest="end_date", type=parse_iso_date)
    generate.add_argument("--database", type=Path)
    generate.add_argument("--verbose", action="store_true")
    analytics = commands.add_parser("analytics", help="analyze portfolio history")
    analytics_commands = analytics.add_subparsers(
        dest="analytics_command", required=True
    )
    analytics_portfolio = analytics_commands.add_parser(
        "portfolio", help="analyze aggregate portfolio snapshots"
    )
    analytics_portfolio.add_argument("--from", dest="start_date", type=parse_iso_date)
    analytics_portfolio.add_argument("--to", dest="end_date", type=parse_iso_date)
    analytics_portfolio.add_argument("--json", action="store_true", dest="json_output")
    analytics_portfolio.add_argument("--database", type=Path)
    analytics_portfolio.add_argument("--verbose", action="store_true")
    pnl = commands.add_parser("pnl", help="inspect realized and annual P/L")
    pnl_commands = pnl.add_subparsers(dest="pnl_command", required=True)
    realized = pnl_commands.add_parser(
        "realized", help="list ledger-derived realized SELL results"
    )
    realized.add_argument("--year", type=int)
    realized.add_argument("--symbol")
    realized.add_argument("--json", action="store_true", dest="json_output")
    summary = pnl_commands.add_parser("summary", help="show an annual YTD summary")
    summary.add_argument("--year", type=int, default=date.today().year)
    summary.add_argument("--as-of", type=parse_iso_date)
    summary.add_argument("--json", action="store_true", dest="json_output")
    history = pnl_commands.add_parser("history", help="list annual daily snapshots")
    history.add_argument("--year", type=int, default=date.today().year)
    history.add_argument("--from", dest="start_date", type=parse_iso_date)
    history.add_argument("--to", dest="end_date", type=parse_iso_date)
    history.add_argument("--json", action="store_true", dest="json_output")
    for command in (realized, summary, history):
        command.add_argument("--database", type=Path)
        command.add_argument("--verbose", action="store_true")
    liability = commands.add_parser("liability", help="inspect liability principal")
    liability_commands = liability.add_subparsers(
        dest="liability_command", required=True
    )
    liability_history = liability_commands.add_parser(
        "history", help="show replayable principal events"
    )
    liability_history.add_argument("--liability-id")
    liability_principal = liability_commands.add_parser(
        "principal", help="show principal effective on a date"
    )
    liability_principal.add_argument("--liability-id", required=True)
    liability_principal.add_argument("--date", required=True, type=parse_iso_date)
    liability_interest = liability_commands.add_parser(
        "interest", help="inspect or record financing interest"
    )
    liability_interest.add_argument(
        "interest_action", nargs="?", choices=("inspect", "add"), default="inspect"
    )
    liability_interest.add_argument("--date", required=True, type=parse_iso_date)
    liability_interest.add_argument("--amount", type=parse_decimal)
    liability_interest.add_argument("--liability-id")
    liability_interest.add_argument("--market", choices=tuple(Market))
    liability_interest.add_argument("--symbol")
    liability_interest.add_argument("--sell-order")
    liability_interest.add_argument("--source")
    liability_interest_mode = liability_interest.add_mutually_exclusive_group()
    liability_interest_mode.add_argument("--dry-run", action="store_true")
    liability_interest_mode.add_argument("--apply", action="store_true")
    for command in (liability_history, liability_principal, liability_interest):
        command.add_argument("--database", type=Path)
        command.add_argument("--verbose", action="store_true")
    daily_report = commands.add_parser(
        "daily-report", help="generate and deliver a persisted daily report"
    )
    daily_report_commands = daily_report.add_subparsers(
        dest="daily_report_command", required=True
    )
    send = daily_report_commands.add_parser("send", help="send the daily report")
    send.add_argument("--date", type=parse_iso_date)
    send.add_argument("--dry-run", action="store_true")
    send.add_argument("--force", action="store_true")
    send.add_argument("--debug", action="store_true")
    send.add_argument("--database", type=Path)
    send.add_argument("--verbose", action="store_true")
    email = commands.add_parser("email", help="manage email authorization")
    email_commands = email.add_subparsers(dest="email_command", required=True)
    authorize = email_commands.add_parser(
        "authorize", help="authorize Microsoft Graph email delivery"
    )
    authorize.add_argument("--verbose", action="store_true")
    authorize.add_argument("--debug", action="store_true")
    for command_name in ("status", "verify"):
        command = commands.add_parser(command_name)
        command.add_argument("--database", type=Path)
        command.add_argument("--verbose", action="store_true")
        if command_name == "verify":
            command.add_argument(
                "--allow-market-source-warning",
                action="store_true",
                help="treat TWSE, TPEx, and market-calendar probe failures as warnings",
            )
    return parser


def _error_exit_code(error: Exception) -> ExitCode:
    if isinstance(error, DailyReportDeliveryError):
        return ExitCode.PROVIDER_ERROR
    if isinstance(error, BrokerActualInterestError):
        return ExitCode.SECURITY_ERROR
    if isinstance(error, DatabaseMigrationError):
        return ExitCode.CONFIG_OR_DATABASE_ERROR
    if isinstance(error, DailyReportSnapshotMissingError):
        return ExitCode.CONFIG_OR_DATABASE_ERROR
    if isinstance(error, InvalidAnalyticsPeriodError):
        return ExitCode.CLI_ERROR
    if isinstance(error, (AnalyticsDataUnavailableError, AnalyticsRepositoryError)):
        return ExitCode.CONFIG_OR_DATABASE_ERROR
    if isinstance(error, ValuationRepositoryError):
        return ExitCode.CONFIG_OR_DATABASE_ERROR
    if isinstance(error, ValuationDataUnavailableError):
        return ExitCode.SECURITY_ERROR
    if isinstance(error, HoldingQueryError):
        return ExitCode.SECURITY_ERROR
    if isinstance(error, BootstrapImportError):
        return ExitCode.SECURITY_ERROR
    if isinstance(error, StockNetEquityImportError):
        return ExitCode.SECURITY_ERROR
    if isinstance(error, CorporateActionError):
        return ExitCode.SECURITY_ERROR
    if isinstance(error, WatchlistError):
        return ExitCode.SECURITY_ERROR
    if isinstance(error, DividendEventError):
        return ExitCode.SECURITY_ERROR
    if isinstance(error, SourceDateError):
        return ExitCode.SOURCE_DATE_ERROR
    if isinstance(error, ProviderDataError):
        return ExitCode.PROVIDER_ERROR
    if isinstance(error, (SymbolNotFoundError, SuspendedSecurityError)):
        return ExitCode.SECURITY_ERROR
    if isinstance(error, DuplicateSnapshotError):
        return ExitCode.DUPLICATE_SNAPSHOT
    if isinstance(error, (ConfigurationError, sqlite3.Error, OSError, ValueError)):
        return ExitCode.CONFIG_OR_DATABASE_ERROR
    return ExitCode.INTERNAL_ERROR


def main(argv: Sequence[str] | None = None) -> int:
    """Run a PAMS command and return its explicit process exit code."""
    arguments = build_parser().parse_args(argv)
    try:
        if arguments.command == "report" and arguments.report_command is None:
            report_date = taipei_today()
            try:
                answer = input(
                    f"Recalculate and send PAMS Daily Report for {report_date} (Asia/Taipei)? [y/N] "
                )
            except EOFError:
                answer = ""
            if answer.strip().casefold() != "y":
                print("Cancelled")
                return int(ExitCode.SUCCESS)
            configured = arguments.config or os.environ.get("PAMS_REPORT_CONFIG")
            if configured:
                config_path = Path(configured).expanduser().resolve()
                if not config_path.is_file() or not load_dotenv(
                    config_path, override=True
                ):
                    raise ValueError("Manual report configuration is unavailable")
                get_settings.cache_clear()
            with compose_daily_report() as application:
                assert application.send_daily_report is not None
                result = application.send_daily_report.execute(report_date, force=True)
            print(_format_daily_report_delivery(result))
            return int(ExitCode.SUCCESS)
        if arguments.command == "db":
            command = arguments.db_command
            url = database_url_for_override(
                arguments.database, get_settings().database_url
            )
            database = open_database(url, create=command == "init")
            try:
                if command == "preflight":
                    names = (
                        arguments.dashboard_role,
                        arguments.daily_report_role,
                        arguments.migration_role,
                    )
                    if any(names) and not all(names):
                        raise ValueError(
                            "Supply all three PostgreSQL role names together"
                        )
                    roles = RuntimeRoles(*names) if all(names) else None
                    if database.backend == "postgresql":
                        database.connection.execute("BEGIN READ ONLY")
                    else:
                        database.connection.execute("PRAGMA query_only = ON")
                    version = validate_deployment(database, roles)
                elif command == "schema-status":
                    version = database.validate_schema()
                else:
                    version = database.manage_schema(upgrade=command == "upgrade")
            finally:
                database.connection.close()
            print(f"PAMS {database.backend} schema version: {version}")
            return int(ExitCode.SUCCESS)
        if arguments.command == "demo-data":
            result = compose_demo_data().execute(arguments.database)
            print(format_demo_data_report(result))
            return int(ExitCode.SUCCESS)
        if arguments.command == "migrate":
            result = compose_database_migration().execute()
            print(_format_database_migration(result))
            return int(ExitCode.SUCCESS)
        if arguments.command == "email":
            authorization = compose_email_authorization()
            authorization.execute(_show_device_authorization_prompt)
            print("Microsoft email authorization complete; token cache updated.")
            return int(ExitCode.SUCCESS)
        if (
            arguments.command == "liability"
            and arguments.liability_command == "interest"
            and arguments.interest_action == "add"
        ):
            required = {
                "--amount": arguments.amount,
                "--liability-id": arguments.liability_id,
                "--market": arguments.market,
                "--symbol": arguments.symbol,
                "--sell-order": arguments.sell_order,
                "--source": arguments.source,
            }
            missing = [name for name, value in required.items() if value is None]
            if missing or arguments.dry_run == arguments.apply:
                raise BrokerActualInterestError(
                    "liability interest add requires all event fields and "
                    "exactly one of --dry-run/--apply"
                    + (f"; missing: {', '.join(missing)}" if missing else "")
                )
            with compose_broker_actual_interest(
                arguments.database,
                verbose=arguments.verbose,
                apply=arguments.apply,
            ) as use_case:
                plan = use_case.execute(
                    RecordBrokerActualInterestCommand(
                        event_date=arguments.date,
                        amount=arguments.amount,
                        liability_id=arguments.liability_id,
                        market=Market(arguments.market),
                        symbol=arguments.symbol,
                        sell_order=arguments.sell_order,
                        source=arguments.source,
                    ),
                    apply=arguments.apply,
                )
            print(_format_broker_actual_interest(plan))
            return int(ExitCode.SUCCESS)
        if arguments.command == "fx":
            with compose_fx_backfill(
                arguments.database, verbose=arguments.verbose
            ) as use_case:
                result = use_case.execute(
                    *arguments.pair,
                    arguments.start_date,
                    arguments.end_date,
                    apply=arguments.apply,
                )
            print(_format_fx_backfill(result))
            return int(ExitCode.SUCCESS)
        if arguments.command == "stock-net-equity":
            with compose_stock_net_equity_import(
                arguments.database, verbose=arguments.verbose
            ) as use_case:
                result = use_case.execute(arguments.source, apply=arguments.apply)
            print(_format_stock_net_equity_import(result))
            return int(ExitCode.SUCCESS)
        if (
            arguments.command == "transaction"
            and arguments.transaction_command == "bootstrap-import"
        ):
            with compose_bootstrap_import(arguments.database) as use_case:
                result = use_case.preview(arguments.source, arguments.targets)
                if arguments.apply:
                    print(format_bootstrap_import_preview(result))
                    print(f"Target database: {result.database}")
                    confirmed = (
                        arguments.yes
                        or input(
                            "Type APPLY to replace the reconciled 2026 ledger: "
                        ).strip()
                        == "APPLY"
                    )
                    if not confirmed:
                        print(
                            "Bootstrap import cancelled; no database changes performed."
                        )
                        return int(ExitCode.SUCCESS)
                    result = use_case.apply(arguments.source, arguments.targets)
            print(format_bootstrap_import_preview(result))
            return int(ExitCode.SUCCESS if result.passed else ExitCode.SECURITY_ERROR)
        if arguments.command == "daily-report":
            print(f"Email Transport : {selected_email_transport()}")
            composer = lambda database, verbose: compose_daily_report(  # noqa: E731
                database, verbose=verbose, dry_run=arguments.dry_run
            )
        elif arguments.command == "update":
            composer = compose_application
        elif (
            (
                arguments.command == "holdings"
                and arguments.holdings_command == "rebuild"
                and arguments.apply
            )
            or (
                arguments.command == "transaction"
                and arguments.transaction_command == "add"
            )
            or arguments.command == "corporate-action"
            or (
                arguments.command == "watchlist"
                and arguments.watchlist_command in {"add", "remove"}
            )
            or (
                arguments.command == "dividend"
                and arguments.dividend_command == "update"
            )
        ):
            composer = compose_ledger_operations
        else:
            composer = compose_operations
        with composer(
            arguments.database,
            verbose=getattr(arguments, "verbose", False),
        ) as application:
            if arguments.command == "broker":
                if arguments.broker_command == "reconcile":
                    assert application.reconcile_broker is not None
                    plan = application.reconcile_broker.execute(
                        arguments.source,
                        start_date=arguments.start_date,
                        end_date=arguments.end_date,
                    )
                    print(
                        format_reconciliation(plan, json_output=arguments.json_output)
                    )
                else:
                    assert application.import_broker is not None
                    preview = application.import_broker.execute(
                        arguments.source,
                        apply=False,
                        start_date=arguments.start_date,
                        end_date=arguments.end_date,
                    )
                    print(format_apply_plan(preview, json_output=arguments.json_output))
                    if arguments.apply:
                        result = application.import_broker.execute(
                            arguments.source,
                            apply=True,
                            expected_fingerprint=(
                                preview.plan.reconciliation.source_fingerprint
                            ),
                            start_date=arguments.start_date,
                            end_date=arguments.end_date,
                        )
                        print(
                            format_apply_plan(result, json_output=arguments.json_output)
                        )
                return int(ExitCode.SUCCESS)
            if arguments.command == "daily-report":
                assert application.send_daily_report is not None
                result = application.send_daily_report.execute(
                    arguments.date,
                    dry_run=arguments.dry_run,
                    force=arguments.force,
                )
                print(_format_daily_report_delivery(result))
                return int(ExitCode.SUCCESS)
            if arguments.command == "analytics":
                assert application.analyze_portfolio is not None
                analytics = application.analyze_portfolio.execute(
                    arguments.start_date, arguments.end_date
                )
                print(
                    format_portfolio_analytics(
                        analytics, json_output=arguments.json_output
                    )
                )
                return int(ExitCode.SUCCESS)
            if arguments.command == "pnl":
                assert application.annual_pnl is not None
                if arguments.pnl_command == "realized":
                    output = format_realized_sales(
                        application.annual_pnl.realized_sales(
                            year=arguments.year, symbol=arguments.symbol
                        ),
                        json_output=arguments.json_output,
                    )
                elif arguments.pnl_command == "summary":
                    output = format_annual_summary(
                        application.annual_pnl.summary(
                            year=arguments.year, as_of=arguments.as_of
                        ),
                        json_output=arguments.json_output,
                    )
                else:
                    output = format_annual_history(
                        application.annual_pnl.history(
                            year=arguments.year,
                            start_date=arguments.start_date,
                            end_date=arguments.end_date,
                        ),
                        json_output=arguments.json_output,
                    )
                print(output)
                return int(ExitCode.SUCCESS)
            if arguments.command == "liability":
                assert application.liability_principal is not None
                if arguments.liability_command == "principal":
                    principal = application.liability_principal.principal(
                        arguments.liability_id, arguments.date
                    )
                    print("PAMS Liability Principal")
                    print(f"Liability: {arguments.liability_id}")
                    print(f"Date: {arguments.date}")
                    print(f"Principal: NT${principal:,.2f}")
                elif arguments.liability_command == "history":
                    points = application.liability_principal.history(
                        arguments.liability_id
                    )
                    print("PAMS Liability Principal History")
                    for point in points:
                        event = point.event
                        print(
                            f"{event.effective_date} | {event.liability_id} | "
                            f"{event.sequence} | {event.event_type.value} | "
                            f"{event.principal_delta:+} | {point.principal}"
                        )
                    print(f"Count: {len(points)}")
                elif arguments.interest_action == "inspect":
                    assert application.financing_interest is not None
                    items = application.financing_interest.inspect(arguments.date)
                    print("PAMS Financing Interest")
                    print(f"Accrual date: {arguments.date.isoformat()}")
                    for item in items:
                        print("")
                        print(f"Liability: {item.liability_id}")
                        print(f"Principal: {item.principal}")
                        print(f"Annual rate: {item.annual_rate}")
                        print(f"Daily interest: {item.daily_interest}")
                        print(f"Status: {'persisted' if item.persisted else 'missing'}")
                return int(ExitCode.SUCCESS)
            if arguments.command == "report":
                assert application.valuate_portfolio is not None
                assert application.analyze_portfolio is not None
                analytics = None
                analytics_unavailable = None
                try:
                    analytics = application.analyze_portfolio.execute(
                        arguments.start_date, arguments.end_date
                    )
                except PortfolioAnalyticsError as error:
                    analytics_unavailable = analytics_error_message(error)
                daily_report = DailyReportBuilder().build(
                    application.valuate_portfolio.execute(),
                    analytics,
                    analytics_unavailable=analytics_unavailable,
                )
                renderer = (
                    HtmlReportRenderer() if arguments.html else MarkdownReportRenderer()
                )
                rendered = renderer.render(daily_report)
                if arguments.output:
                    arguments.output.write_text(rendered, encoding="utf-8")
                else:
                    sys.stdout.write(rendered)
                return int(ExitCode.SUCCESS)
            if arguments.command == "portfolio":
                assert application.valuate_portfolio is not None
                print(
                    format_portfolio_valuation(
                        application.valuate_portfolio.execute(),
                        json_output=arguments.json_output,
                    )
                )
                return int(ExitCode.SUCCESS)
            if arguments.command == "holdings":
                if arguments.holdings_command in {"list", "show"}:
                    assert application.query_holdings is not None
                    result = application.query_holdings.execute(
                        (
                            arguments.symbol
                            if arguments.holdings_command == "show"
                            else None
                        ),
                        as_of_date=arguments.as_of,
                    )
                    print(
                        format_holding_detail(result)
                        if arguments.holdings_command == "show"
                        else format_holdings_list(result)
                    )
                    return int(ExitCode.SUCCESS)
                assert application.apply_rebuilt_holdings is not None
                plan = application.apply_rebuilt_holdings.execute(
                    apply=arguments.apply,
                    allow_unmatched_holdings=arguments.allow_unmatched,
                )
                print(
                    format_holding_change_plan_json(plan)
                    if arguments.json_output
                    else format_holding_change_plan(plan)
                )
                return int(ExitCode.SUCCESS)
            if arguments.command == "transaction":
                if arguments.transaction_command == "add":
                    assert application.add_transaction is not None
                    command = AddTransactionCommand(
                        symbol=arguments.symbol,
                        market={
                            "TWSE": "TWSE",
                            "TPEX": "TPEx",
                            "US": "US",
                        }[arguments.market],
                        transaction_type=arguments.type,
                        trade_date=arguments.trade_date,
                        settlement_date=(
                            arguments.settlement_date or arguments.trade_date
                        ),
                        quantity=arguments.quantity,
                        price=arguments.price,
                        fees=arguments.fees,
                        taxes=arguments.taxes,
                        currency=arguments.currency,
                        transaction_id=arguments.transaction_id,
                        notes=arguments.notes,
                        financing_type=arguments.financing,
                        broker_order=arguments.broker_order,
                        margin_principal=arguments.margin_principal,
                        margin_principal_repayment=(
                            arguments.margin_principal_repayment
                        ),
                        actual_margin_interest=arguments.actual_margin_interest,
                        interest_source=arguments.interest_source,
                    )
                    record = (
                        application.add_transaction.execute(command, apply=False)
                        if arguments.dry_run
                        else application.add_transaction.execute(command)
                    )
                    print(format_transaction_record(record))
                    return int(ExitCode.SUCCESS)
                assert application.list_transactions is not None
                result = application.list_transactions.execute(
                    symbol=arguments.symbol,
                    start_date=arguments.from_date,
                    end_date=arguments.to_date,
                )
                print(
                    format_transaction_list(result, json_output=arguments.json_output)
                )
                return int(ExitCode.SUCCESS)
            if arguments.command == "corporate-action":
                assert application.add_corporate_action is not None
                action = application.add_corporate_action.execute(
                    AddCorporateActionCommand(
                        symbol=arguments.symbol,
                        market=Market(
                            {"TWSE": "TWSE", "TPEX": "TPEx", "US": "US"}[
                                arguments.market
                            ]
                        ),
                        effective_date=arguments.effective_date,
                        quantity_multiplier=arguments.ratio,
                        source=arguments.source,
                        reference=arguments.reference,
                        notes=arguments.notes,
                    )
                )
                print("PAMS Corporate Action")
                print(f"Symbol: {action.symbol}")
                print(f"Market: {action.market.value}")
                print(f"Effective date: {action.effective_date.isoformat()}")
                print(f"Quantity multiplier: {action.quantity_multiplier}")
                print(f"Source: {action.source}")
                return int(ExitCode.SUCCESS)
            if arguments.command == "watchlist":
                assert application.watchlist is not None
                if arguments.watchlist_command == "add":
                    item = application.watchlist.add(
                        arguments.symbol,
                        arguments.market,
                        display_name=arguments.name,
                        target_price=arguments.target_price,
                        buy_below_price=arguments.buy_below,
                        notes=arguments.notes,
                    )
                    print(_format_watchlist((item,)))
                elif arguments.watchlist_command == "list":
                    print(_format_watchlist(application.watchlist.list()))
                elif arguments.watchlist_command == "show":
                    print(
                        _format_watchlist(
                            (application.watchlist.show(arguments.symbol),)
                        )
                    )
                else:
                    application.watchlist.remove(arguments.symbol)
                    print(
                        f"Removed watchlist entry: {arguments.symbol.strip().upper()}"
                    )
                return int(ExitCode.SUCCESS)
            if arguments.command == "dividend":
                assert application.dividend_events is not None
                if arguments.dividend_command == "update":
                    market = Market(arguments.market) if arguments.market else None
                    result = application.dividend_events.update(
                        market=market,
                        start_date=arguments.start_date,
                        end_date=arguments.end_date,
                    )
                    print(
                        f"PAMS Dividend Update\nFetched: {result.fetched}\n"
                        f"Upserted: {result.upserted}\n"
                        f"Payment dates enriched: {result.payment_dates_enriched}\n"
                        "Payment-date enrichment: "
                        + (
                            "available"
                            if result.payment_enrichment_available
                            else "unavailable"
                        )
                    )
                elif arguments.dividend_command == "list":
                    start_date, end_date = _dividend_scope_dates(
                        arguments.scope, arguments.start_date, arguments.end_date
                    )
                    print(
                        _format_dividends(
                            application.dividend_events.list(
                                start_date=start_date,
                                end_date=end_date,
                            )
                        )
                    )
                else:
                    print(
                        _format_dividends(
                            application.dividend_events.show(
                                arguments.symbol, year=arguments.year
                            )
                        )
                    )
                return int(ExitCode.SUCCESS)
            if arguments.command == "status":
                print(format_status_report(application.portfolio_status.execute()))
                return int(ExitCode.SUCCESS)
            if arguments.command == "verify":
                verification = application.verify_system.execute(
                    allow_market_source_warning=arguments.allow_market_source_warning
                )
                print(format_verification_report(verification))
                return int(
                    ExitCode.VERIFICATION_FAILED
                    if verification.failed
                    else ExitCode.SUCCESS
                )
            result = application.update_portfolio.execute(
                arguments.date,
                dry_run=arguments.dry_run,
                force=arguments.force,
            )
            report = (
                format_json_report(result)
                if arguments.json_output
                else format_human_report(result)
            )
            print(report)
            return int(ExitCode.SUCCESS)
    except Exception as error:
        if arguments.command == "migrate":
            settings = get_settings()
            print("PAMS Database Migration", file=sys.stderr)
            print(
                "Source database: "
                + (
                    redact_database_url(settings.migration_source_url)
                    if settings.migration_source_url
                    else "not configured"
                ),
                file=sys.stderr,
            )
            print(
                f"Destination database: {redact_database_url(settings.database_url)}",
                file=sys.stderr,
            )
            print("Rows copied: 0", file=sys.stderr)
            print("Elapsed time: unavailable", file=sys.stderr)
            print("Result: failure", file=sys.stderr)
        print(f"pams: {error}", file=sys.stderr)
        if getattr(arguments, "verbose", False) or getattr(arguments, "debug", False):
            traceback.print_exc()
        return int(_error_exit_code(error))


def _format_watchlist(items: tuple[object, ...]) -> str:
    """Render watchlist DTOs without deriving recommendations."""
    lines = [
        "PAMS Watchlist",
        "Symbol | Market | Name | Latest | Quote Date | Target | Buy Below | Notes",
    ]

    def display(values: dict[str, object], key: str) -> object:
        return values[key] if values[key] is not None else "N/A"

    for item in items:
        values = vars(item)
        lines.append(
            f"{values['symbol']} | {values['market']} | {display(values, 'display_name')} | "
            f"{display(values, 'latest_price')} | {display(values, 'quote_date')} | "
            f"{display(values, 'target_price')} | {display(values, 'buy_below_price')} | "
            f"{display(values, 'notes')}"
        )
    lines.append(f"Count: {len(items)}")
    return "\n".join(lines)


def _format_dividends(items: tuple[object, ...]) -> str:
    """Render persisted official dividend events without calculations."""
    lines = [
        "PAMS Dividend Calendar",
        "Date | Symbol | Market | Name | Cash/Share | Stock/Share | Payment | Source",
    ]

    def display(values: dict[str, object], key: str) -> object:
        value = values[key]
        if isinstance(value, Decimal):
            return f"{value:f}".rstrip("0").rstrip(".") or "0"
        return value if value is not None else "N/A"

    for item in items:
        values = vars(item)
        lines.append(
            f"{values['ex_dividend_date']} | {values['symbol']} | "
            f"{values['market'].value} | {values['name']} | "
            f"{display(values, 'cash_dividend_per_share')} | "
            f"{display(values, 'stock_dividend_per_share')} | "
            f"{display(values, 'payment_date')} | "
            f"{values['source']}"
        )
    lines.append(f"Count: {len(items)}")
    return "\n".join(lines)


def _format_fx_backfill(result: object) -> str:
    """Render provider observations and insert-only persistence counts."""
    from pams.application import FxBackfillResult

    assert isinstance(result, FxBackfillResult)
    pair = f"{result.base_currency.value}/{result.quote_currency.value}"
    lines = [
        "PAMS Historical FX Backfill",
        f"Database: {result.database}",
        f"Pair: {pair}",
        f"Range: {result.start_date} to {result.end_date}",
        f"Provider observations: {len(result.observations)}",
    ]
    lines.extend(f"  {item.rate_date}: {item.rate}" for item in result.observations)
    lines.extend(
        (
            f"Existing dates: {len(result.existing_dates)}",
            f"Missing dates: {len(result.missing_dates)}",
            f"Inserted: {result.inserted}",
            f"Result: {'applied' if result.applied else 'dry-run; no database writes'}",
        )
    )
    return "\n".join(lines)


def _format_stock_net_equity_import(result: object) -> str:
    """Render controlled history counts without exposing local source paths."""
    from domain import StockNetEquityQuality
    from pams.application import StockNetEquityImportResult

    assert isinstance(result, StockNetEquityImportResult)
    lines = [
        "PAMS Stock Net Equity History Import",
        f"Database: {result.database}",
        f"Range: {result.start_date} to {result.end_date}",
        f"Rows: {len(result.rows)}",
        f"VERIFIED: {result.quality_count(StockNetEquityQuality.VERIFIED)}",
        "ESTIMATED_LIABILITY: "
        f"{result.quality_count(StockNetEquityQuality.ESTIMATED_LIABILITY)}",
        f"UNKNOWN: {result.quality_count(StockNetEquityQuality.UNKNOWN)}",
        f"Existing: {result.existing}",
        f"Missing: {result.missing}",
        f"Inserted: {result.inserted}",
        f"Result: {'applied' if result.applied else 'dry-run; no database writes'}",
    ]
    return "\n".join(lines)


def _format_broker_actual_interest(result: object) -> str:
    """Render a concise, auditable actual-interest dry-run/apply manifest."""
    event = result.event
    lines = [
        "PAMS Broker Actual Margin Interest",
        f"Mode: {'APPLY' if result.applied else 'DRY-RUN'}",
        f"Event ID: {event.id}",
        f"Event date: {event.event_date}",
        f"Amount: NT${event.amount}",
        f"Source: {event.source}",
        f"Description: {event.description}",
        f"Replaces accrual: {result.replacement_event_id}",
        f"Replaced accrual amount: NT${result.replaced_accrual_amount}",
        f"Reversal event: {result.reversal_event.id if result.reversal_event else 'none'}",
        f"Events to insert: {len(result.events_to_insert)}",
        f"Inserted: {result.inserted}",
        f"Already recorded: {'yes' if result.already_recorded else 'no'}",
        f"Annual financing cost delta: NT${result.annual_financing_cost_delta}",
        "Principal events: 0",
        "Liability master updates: 0",
    ]
    return "\n".join(lines)


def _dividend_scope_dates(
    scope: str, start_date: date | None, end_date: date | None
) -> tuple[date | None, date | None]:
    if start_date is not None or end_date is not None:
        return start_date, end_date
    today = date.today()
    if scope == "current_year":
        return date(today.year, 1, 1), date(today.year, 12, 31)
    if scope == "next_90_days":
        return today, today + timedelta(days=90)
    return None, None


def _format_daily_report_delivery(result: object) -> str:
    """Render a stable operational delivery outcome."""
    from pams.application import DailyReportSendResult

    assert isinstance(result, DailyReportSendResult)
    lines = [
        "PAMS Daily Report",
        f"Report date: {result.report_date}",
        f"Recipient: {result.recipient}",
    ]
    if result.status == "already_sent":
        lines.append(
            f"No email sent: report already delivered for {result.report_date}"
        )
    elif result.status == "dry_run":
        lines.extend((f"Subject: {result.subject}", "Result: dry-run; no email sent"))
    else:
        lines.append("Result: sent")
    return "\n".join(lines)


def _format_database_migration(result: object) -> str:
    """Render one successful database migration."""
    from pams.application import DatabaseMigrationResult

    assert isinstance(result, DatabaseMigrationResult)
    rows = "\n".join(f"  {table}: {count}" for table, count in result.rows_copied)
    return "\n".join(
        (
            "PAMS Database Migration",
            f"Source database: {result.source_database}",
            f"Destination database: {result.destination_database}",
            f"Rows copied: {result.total_rows}",
            rows,
            f"Elapsed time: {result.elapsed_seconds:.3f} seconds",
            "Result: success",
        )
    )


def _show_device_authorization_prompt(verification_url: str, user_code: str) -> None:
    """Display only the safe fields needed for interactive device consent."""
    print("Microsoft Email Authorization")
    print(f"Verification URL: {verification_url}")
    print(f"User code: {user_code}")
    print("Waiting for authorization...")
