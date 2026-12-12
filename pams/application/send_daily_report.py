"""Daily portfolio report delivery orchestration."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Protocol
from uuid import uuid4

from domain import (
    AnnualPnlSnapshot,
    AnnualRealizedPerformance,
    Currency,
    DailyReportSections,
    DailySnapshot,
    Market,
    PositionSnapshot,
    RealizedPnlBySymbol,
    StockNetEquityQuality,
)
from market_calendar import MarketCalendarUnavailableError
from market_data import ProviderDataError
from market_data.exceptions import TemporaryProviderUnavailableError
from pams.application.annual_pnl import AnnualPnlUseCase
from pams.application.bootstrap_import import resolve_security_name
from pams.application.dto import UpdateMode
from pams.application.report_sections import BuildReportSectionsUseCase
from pams.application.update_portfolio import UpdatePortfolioUseCase
from repositories import (
    AnnualPnlSnapshotRepository,
    HoldingRepository,
    LiabilityRepository,
    PositionSnapshotRepository,
    SnapshotRepository,
    StockNetEquityHistoryRepository,
)
from services import PortfolioService

REPORT_TYPE = "daily_portfolio"
STOCK_NET_EQUITY_HISTORY_START = date(2023, 8, 7)
PORTFOLIO_TREND_WEEKS = 10
_LOGGER = logging.getLogger(__name__)


def taipei_today() -> date:
    """Use Taiwan's reporting date on every host."""
    return datetime.now(timezone(timedelta(hours=8))).date()


class DailyReportError(RuntimeError):
    """Base class for controlled daily-report failures."""


class DailyReportSnapshotMissingError(DailyReportError):
    """The requested aggregate snapshot does not exist."""


class DailyReportDeliveryError(DailyReportError):
    """The transport failed and the delivery remains retryable."""


class DailyReportValuationIncompleteError(DailyReportError):
    """Required position valuation inputs are absent from the report snapshot."""


@dataclass(frozen=True)
class ChartSource:
    """Transport-neutral HTML URI and optional MIME-related image."""

    uri: str
    attachment: "InlineImage | None" = None
    net_equity_uri: str | None = None
    annual_uri: str | None = None
    annual_attachment: "InlineImage | None" = None


@dataclass(frozen=True)
class DailyEmailPosition:
    symbol: str
    name: str
    quantity: Decimal
    average_cost: Decimal
    close_price: Decimal | None
    daily_return: Decimal | None
    market_value: Decimal | None
    unrealized_pnl: Decimal | None
    unrealized_return: Decimal | None
    portfolio_weight: Decimal | None
    daily_profit_loss: Decimal | None
    daily_profit_loss_percentage: Decimal | None
    daily_profit_loss_share: Decimal | None
    market: Market = Market.TWSE
    native_currency: Currency = Currency.TWD
    quote_date: date | None = None
    fx_rate: Decimal = Decimal("1")
    fx_rate_date: date | None = None


@dataclass(frozen=True)
class DailyEmailHistoryPoint:
    snapshot_date: date
    total_market_value: Decimal
    net_asset_value: Decimal | None
    total_pnl_ytd: Decimal | None = None
    realized_pnl_ytd: Decimal | None = None
    unrealized_pnl: Decimal | None = None
    dividend_income_ytd: Decimal | None = None
    daily_profit_loss: Decimal | None = None


@dataclass(frozen=True)
class StockNetEquityHistoryPoint:
    snapshot_date: date
    net_asset_value: Decimal | None
    quality_status: StockNetEquityQuality | None = StockNetEquityQuality.VERIFIED
    is_expected_market_closure: bool = False


@dataclass(frozen=True)
class DailyEmailAnnualPerformance:
    """Persisted annual accounting truth prepared for email presentation."""

    snapshot: AnnualPnlSnapshot
    realized: AnnualRealizedPerformance
    realized_by_symbol: tuple[RealizedPnlBySymbol, ...]
    history: tuple[AnnualRealizedPerformance, ...] = ()


@dataclass(frozen=True)
class DailyEmailReport:
    report_date: date
    verified_source_date: date | None
    total_market_value: Decimal
    total_cost_basis: Decimal
    total_unrealized_pnl: Decimal
    total_return: Decimal
    total_liabilities: Decimal
    net_asset_value: Decimal
    liability_ratio: Decimal
    daily_profit_loss: Decimal
    daily_profit_loss_percentage: Decimal
    history: tuple[DailyEmailHistoryPoint, ...]
    positions: tuple[DailyEmailPosition, ...]
    sections: DailyReportSections = DailyReportSections()
    annual_performance: DailyEmailAnnualPerformance | None = None
    annual_warning: str | None = None
    net_equity_history: tuple[StockNetEquityHistoryPoint, ...] = ()
    market_data_warning: str | None = None


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    plain_text: str
    html: str
    inline_images: tuple["InlineImage", ...] = ()


@dataclass(frozen=True)
class InlineImage:
    content_id: str
    filename: str
    content_type: str
    content: bytes


@dataclass(frozen=True)
class EmailEnvelope:
    sender: str
    recipient: str
    subject: str
    plain_text: str
    html: str
    inline_images: tuple[InlineImage, ...] = ()


@dataclass(frozen=True)
class DailyReportSendResult:
    report_date: date
    recipient: str
    subject: str
    status: str


class EmailTransport(Protocol):
    def send(self, envelope: EmailEnvelope) -> None: ...


class DailyEmailRenderer(Protocol):
    def render(
        self, report: DailyEmailReport, chart_source: ChartSource | None = None
    ) -> RenderedEmail: ...


class DividendEventRefresher(Protocol):
    """Refresh official dividend events for the active portfolio."""

    def update(
        self,
        *,
        market: Market | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> object: ...


class ReportAssetStore(Protocol):
    """Publish a generated report asset and return its public HTTPS URL."""

    def publish(
        self,
        content: bytes,
        content_type: str,
        object_name: str,
    ) -> str: ...


class ReportDeliveryRepository(Protocol):
    def claim(self, report_type: str, report_date: date, recipient: str) -> bool: ...

    def mark_sent(
        self, report_type: str, report_date: date, recipient: str, sent_at: datetime
    ) -> None: ...

    def mark_failed(
        self, report_type: str, report_date: date, recipient: str, error: str
    ) -> None: ...


class SendDailyReportUseCase:
    """Update when automatic, load persisted report facts, and deliver once."""

    def __init__(
        self,
        update_portfolio: UpdatePortfolioUseCase,
        snapshots: SnapshotRepository,
        positions: PositionSnapshotRepository,
        holdings: HoldingRepository,
        deliveries: ReportDeliveryRepository,
        renderer: DailyEmailRenderer,
        transport: EmailTransport,
        sender: str,
        recipient: str,
        asset_store: ReportAssetStore | None = None,
        section_builder: BuildReportSectionsUseCase | None = None,
        today: Callable[[], date] = taipei_today,
        annual_pnl: AnnualPnlUseCase | None = None,
        annual_snapshots: AnnualPnlSnapshotRepository | None = None,
        stock_net_equity_history: StockNetEquityHistoryRepository | None = None,
        is_non_trading_day: Callable[[date], bool] | None = None,
        dividend_events: DividendEventRefresher | None = None,
        notify_failures: bool = False,
        liabilities: LiabilityRepository | None = None,
    ) -> None:
        self._update_portfolio = update_portfolio
        self._snapshots = snapshots
        self._positions = positions
        self._holdings = holdings
        self._deliveries = deliveries
        self._renderer = renderer
        self._transport = transport
        self._sender = sender
        self._recipient = recipient
        self._asset_store = asset_store
        self._section_builder = section_builder
        self._today = today
        self._annual_pnl = annual_pnl
        self._annual_snapshots = annual_snapshots
        self._stock_net_equity_history = stock_net_equity_history
        self._is_non_trading_day = is_non_trading_day
        self._dividend_events = dividend_events
        self._notify_failures = notify_failures
        self._liabilities = liabilities

    def _is_expected_market_closure(self, value: date) -> bool:
        """Classify an absent date without fabricating a historical observation."""
        if value.weekday() >= 5:
            return True
        return (
            self._is_non_trading_day(value)
            if self._is_non_trading_day is not None
            else False
        )

    def execute(
        self,
        requested_date: date | None = None,
        *,
        dry_run: bool = False,
        force: bool = False,
    ) -> DailyReportSendResult:
        """Perform one automatic or explicit-date delivery workflow."""
        try:
            return self._execute(requested_date, dry_run=dry_run, force=force)
        except Exception:
            if self._notify_failures and not dry_run:
                self._notify_failure(requested_date or self._today())
            raise

    def _notify_failure(self, report_date: date) -> None:
        notice_type = f"{REPORT_TYPE}:failure-notice"
        try:
            if not self._deliveries.claim(notice_type, report_date, self._recipient):
                return
            message = f"The PAMS Daily Report for {report_date} failed. Check the local report log."
            self._transport.send(
                EmailEnvelope(
                    self._sender,
                    self._recipient,
                    f"PAMS Daily Report failed - {report_date}",
                    message,
                    f"<p>{message}</p>",
                )
            )
            self._deliveries.mark_sent(
                notice_type, report_date, self._recipient, datetime.now(UTC)
            )
        except Exception as error:
            # Retain the claim after an uncertain transport response.
            _LOGGER.warning(
                "Daily report failure notice unavailable: %s", type(error).__name__
            )

    def _execute(
        self, requested_date: date | None, *, dry_run: bool, force: bool
    ) -> DailyReportSendResult:
        accounting_limit = requested_date or self._today()
        # Force without an explicit date also targets today's accounting day.
        if force and requested_date is None and self._annual_pnl is not None:
            requested_date = accounting_limit
        rebuild_options = (
            {"rebuild_annual": True}
            if force and not dry_run and self._annual_pnl is not None
            else {}
        )
        market_warning = None
        if requested_date is None:
            today = accounting_limit
            latest = self._snapshots.get_latest()
            if (
                not force
                and latest is not None
                and latest.snapshot_date == today
                and self._is_complete_snapshot(latest)
            ):
                snapshot = latest
                verified_source_date = latest.snapshot_date
                _LOGGER.info(
                    "Using persisted complete snapshot: date=%s "
                    "source=persisted_daily_snapshot+persisted_position_snapshots",
                    latest.snapshot_date,
                )
            else:
                try:
                    update = self._update_portfolio.execute(
                        dry_run=dry_run, force=force
                    )
                    resolved_date = update.requested_date or update.verified_source_date
                    if resolved_date is None:
                        raise DailyReportSnapshotMissingError(
                            "automatic market-date resolution returned no report date"
                        )
                    snapshot = self._snapshots.get_by_date(resolved_date)
                    if (
                        snapshot is None
                        and update.mode == UpdateMode.ACCOUNTING_UPDATED
                    ):
                        snapshot = self._safe_persisted_fallback(resolved_date)
                    verified_source_date = update.verified_source_date or (
                        snapshot.snapshot_date
                        if snapshot is not None
                        else resolved_date
                    )
                except TemporaryProviderUnavailableError as error:
                    snapshot = self._safe_persisted_fallback(today)
                    if snapshot is None or not self._has_safe_cached_valuation(
                        snapshot
                    ):
                        raise DailyReportSnapshotMissingError(
                            "live market data unavailable and no complete persisted portfolio snapshot is available"
                        ) from error
                    verified_source_date = snapshot.snapshot_date
                    if isinstance(error, MarketCalendarUnavailableError):
                        availability = error.availability
                        sources = ", ".join(
                            market
                            for market, value in (
                                ("TWSE", availability.twse_date),
                                ("TPEx", availability.tpex_date),
                            )
                            if value is None
                        )
                    else:
                        sources = error.provider or "Market data provider"
                    market_warning = (
                        f"{sources} unavailable. Using complete persisted valuation "
                        f"from {snapshot.snapshot_date}. Prices are not refreshed for "
                        f"{today}."
                    )
                    _LOGGER.warning("%s", market_warning)
        elif force:
            update = self._update_portfolio.execute(
                requested_date, dry_run=dry_run, force=True, **rebuild_options
            )
            snapshot = self._snapshots.get_by_date(requested_date)
            if snapshot is None and update.mode == UpdateMode.ACCOUNTING_UPDATED:
                snapshot = self._safe_persisted_fallback(requested_date)
            verified_source_date = update.verified_source_date or (
                snapshot.snapshot_date if snapshot is not None else requested_date
            )
        else:
            snapshot = self._snapshots.get_by_date(requested_date)
            verified_source_date = requested_date
        if snapshot is None or (
            requested_date is not None
            and not force
            and snapshot.snapshot_date != requested_date
        ):
            target = requested_date.isoformat() if requested_date else "latest"
            raise DailyReportSnapshotMissingError(
                f"aggregate portfolio snapshot does not exist for {target}"
            )
        report_date = accounting_limit
        if snapshot.snapshot_date > report_date:
            raise DailyReportSnapshotMissingError(
                "Portfolio snapshot is newer than the report date"
            )
        if self._dividend_events is not None and not dry_run:
            try:
                self._dividend_events.update(
                    start_date=date(report_date.year, 1, 1),
                    end_date=date(report_date.year, 12, 31),
                )
            except ProviderDataError as error:
                _LOGGER.warning(
                    "Official dividend refresh unavailable; using persisted events: "
                    "report_date=%s error_type=%s",
                    report_date,
                    type(error).__name__,
                )
        if self._annual_pnl is not None:
            self._annual_pnl.ensure(
                report_date, persist=not dry_run, valuation_date=snapshot.snapshot_date
            )
            if (
                force
                and not dry_run
                and self._annual_snapshots is not None
                and snapshot.snapshot_date != report_date
            ):
                annual = self._annual_pnl.recalculate(
                    report_date, valuation_date=snapshot.snapshot_date
                )
                self._annual_snapshots.replace(annual)
        report = replace(
            self._build_report(
                snapshot,
                verified_source_date or snapshot.snapshot_date,
                accounting_limit,
            ),
            report_date=report_date,
            market_data_warning=market_warning,
        )
        self._ensure_complete_valuation(snapshot)
        rendered = self._renderer.render(report)
        if dry_run:
            return DailyReportSendResult(
                report_date, self._recipient, rendered.subject, "dry_run"
            )
        manual_id = uuid4().hex if force else None
        delivery_type = (
            f"{REPORT_TYPE}:manual:{manual_id}" if manual_id else REPORT_TYPE
        )
        if not self._deliveries.claim(delivery_type, report_date, self._recipient):
            _LOGGER.info(
                "Daily Report already sent or claimed for %s; skipping delivery",
                report_date,
            )
            return DailyReportSendResult(
                report_date, self._recipient, rendered.subject, "already_sent"
            )
        try:
            if self._asset_store is not None and rendered.inline_images:
                published: dict[str, str] = {}
                for chart in rendered.inline_images:
                    object_filename = (
                        "asset-change.png"
                        if chart.content_id == "pams-asset-change-chart"
                        else chart.filename
                    )
                    chart_url = self._asset_store.publish(
                        chart.content,
                        chart.content_type,
                        (
                            f"daily-report/{report_date.isoformat()}/manual-{manual_id}/{object_filename}"
                            if force
                            else f"daily-report/{report_date.isoformat()}/{object_filename}"
                        ),
                    )
                    if not chart_url.startswith("https://"):
                        raise ValueError("report asset store must return an HTTPS URL")
                    published[chart.content_id] = chart_url
                rendered = self._renderer.render(
                    report,
                    ChartSource(
                        uri=published.get(
                            "pams-asset-change-chart", "cid:pams-asset-change-chart"
                        ),
                        net_equity_uri=published.get(
                            "pams-stock-net-equity-trend-chart"
                        ),
                        annual_uri=published.get("pams-realized-total-pnl-ytd-chart"),
                    ),
                )
            envelope = EmailEnvelope(
                self._sender,
                self._recipient,
                f"{rendered.subject}（更新版）" if force else rendered.subject,
                rendered.plain_text,
                rendered.html,
                rendered.inline_images,
            )
            self._transport.send(envelope)
        except Exception as error:
            if not force:
                # The canonical row can be reclaimed after a failed scheduled
                # attempt. Preserve that attempt under its own audit key.
                self._deliveries.mark_failed(
                    f"{REPORT_TYPE}:failed:{uuid4().hex}",
                    report_date,
                    self._recipient,
                    type(error).__name__,
                )
            self._deliveries.mark_failed(
                delivery_type,
                report_date,
                self._recipient,
                type(error).__name__,
            )
            raise DailyReportDeliveryError(
                f"daily report delivery failed: {type(error).__name__}: {error}"
            ) from error
        self._deliveries.mark_sent(
            delivery_type, report_date, self._recipient, datetime.now(UTC)
        )
        return DailyReportSendResult(
            report_date, self._recipient, envelope.subject, "sent"
        )

    def _safe_persisted_fallback(self, today: date) -> DailySnapshot | None:
        snapshot = self._snapshots.get_latest()
        if (
            snapshot is None
            or snapshot.snapshot_date > today
            or not self._is_complete_snapshot(snapshot)
        ):
            return None
        return snapshot

    def _has_safe_cached_valuation(self, snapshot: DailySnapshot) -> bool:
        if (
            self._liabilities is not None
            and sum(
                (item.principal for item in self._liabilities.list_all()), Decimal("0")
            )
            != snapshot.total_liabilities
        ):
            return False
        return all(
            item.close_price > 0
            and (item.quote_date is None or item.quote_date <= snapshot.snapshot_date)
            and (
                item.fx_rate_date is None or item.fx_rate_date <= snapshot.snapshot_date
            )
            and (
                item.market is not Market.US
                or (item.quote_date is not None and item.fx_rate_date is not None)
            )
            for item in self._positions.list_by_date(snapshot.snapshot_date)
        )

    def _is_complete_snapshot(self, snapshot: DailySnapshot) -> bool:
        active_holdings = {
            holding.id: holding
            for holding in self._holdings.list_all()
            if holding.quantity > 0
        }
        if not active_holdings:
            return False
        positions = self._positions.list_by_date(snapshot.snapshot_date)
        positions_by_id = {position.holding_id: position for position in positions}
        return (
            len(positions) == len(positions_by_id)
            and positions_by_id.keys() == active_holdings.keys()
            and all(
                position.snapshot_date == snapshot.snapshot_date
                for position in positions
            )
            and all(
                positions_by_id[holding_id].quantity == holding.quantity
                and positions_by_id[holding_id].average_cost == holding.average_cost
                for holding_id, holding in active_holdings.items()
            )
        )

    def _ensure_complete_valuation(self, snapshot: DailySnapshot) -> None:
        """Fail before asset publication when an active position is unvalued."""
        active_holdings = {
            holding.id: holding
            for holding in self._holdings.list_all()
            if holding.quantity > 0
        }
        positions = self._positions.list_by_date(snapshot.snapshot_date)
        positions_by_id = {position.holding_id: position for position in positions}
        missing_positions = sorted(set(active_holdings) - set(positions_by_id))
        invalid_us = sorted(
            holding.symbol
            for holding_id, holding in active_holdings.items()
            if holding.market is Market.US
            and (
                holding_id not in positions_by_id
                or positions_by_id[holding_id].quote_date is None
                or positions_by_id[holding_id].fx_rate_date is None
            )
        )
        if missing_positions or invalid_us:
            symbols = sorted(
                {
                    active_holdings[item].symbol
                    for item in missing_positions
                    if item in active_holdings
                }
                | set(invalid_us)
            )
            _LOGGER.error(
                "FAILED category=VALUATION_COMPLETENESS symbols=%s report_date=%s",
                ",".join(symbols),
                snapshot.snapshot_date,
            )
            raise DailyReportValuationIncompleteError(
                "daily report valuation is incomplete for active positions: "
                + ", ".join(symbols)
            )

    def _build_report(
        self,
        snapshot: DailySnapshot,
        verified_source_date: date,
        accounting_limit: date | None = None,
    ) -> DailyEmailReport:
        holdings = self._holdings.list_all()
        names = {
            holding.id: resolve_security_name(
                holding.symbol, holding.market, holding.name
            )
            for holding in holdings
        }
        persisted = self._positions.list_by_date(snapshot.snapshot_date)
        daily_performance = PortfolioService.calculate_daily_performance(persisted)
        contribution_by_holding = {
            item.holding_id: item for item in daily_performance.positions
        }
        trend_start = snapshot.snapshot_date - timedelta(weeks=PORTFOLIO_TREND_WEEKS)
        historical_snapshots = sorted(
            self._snapshots.list_between_dates(trend_start, snapshot.snapshot_date),
            key=lambda item: item.snapshot_date,
        )
        if not historical_snapshots:
            historical_snapshots = [snapshot]
        historical_positions = self._positions.list_between_dates(
            historical_snapshots[0].snapshot_date,
            historical_snapshots[-1].snapshot_date,
        )
        positions_by_date: dict[date, list[PositionSnapshot]] = {}
        for position in historical_positions:
            positions_by_date.setdefault(position.snapshot_date, []).append(position)
        annual_by_date = (
            {
                item.snapshot_date: item
                for item in self._annual_snapshots.list_between_dates(
                    historical_snapshots[0].snapshot_date,
                    snapshot.snapshot_date,
                )
            }
            if self._annual_snapshots is not None
            else {}
        )
        history = tuple(
            DailyEmailHistoryPoint(
                snapshot_date=item.snapshot_date,
                total_market_value=item.total_market_value,
                net_asset_value=item.net_asset_value,
                daily_profit_loss=PortfolioService.calculate_complete_daily_profit_loss(
                    positions_by_date.get(item.snapshot_date, [])
                ),
                total_pnl_ytd=(
                    annual_by_date[item.snapshot_date].total_pnl_ytd
                    if item.snapshot_date in annual_by_date
                    else None
                ),
                realized_pnl_ytd=(
                    annual_by_date[item.snapshot_date].realized_pnl_ytd
                    if item.snapshot_date in annual_by_date
                    else None
                ),
                unrealized_pnl=(
                    annual_by_date[item.snapshot_date].unrealized_pnl
                    if item.snapshot_date in annual_by_date
                    else None
                ),
                dividend_income_ytd=(
                    annual_by_date[item.snapshot_date].dividend_income_ytd
                    if item.snapshot_date in annual_by_date
                    else None
                ),
            )
            for item in historical_snapshots
        )
        imported = (
            self._stock_net_equity_history.list_between_dates(
                STOCK_NET_EQUITY_HISTORY_START, snapshot.snapshot_date
            )
            if self._stock_net_equity_history is not None
            else []
        )
        net_equity_snapshots = {
            item.snapshot_date: (
                item.stock_net_equity,
                item.quality_status,
                "price=carried-forward" in item.source_reference,
            )
            for item in imported
        }
        for item in self._snapshots.list_between_dates(
            STOCK_NET_EQUITY_HISTORY_START, snapshot.snapshot_date
        ):
            existing = net_equity_snapshots.get(item.snapshot_date)
            if existing is None or existing[1] is not StockNetEquityQuality.UNKNOWN:
                net_equity_snapshots[item.snapshot_date] = (
                    item.net_asset_value,
                    StockNetEquityQuality.VERIFIED,
                    False,
                )
        net_equity_history = tuple(
            StockNetEquityHistoryPoint(
                snapshot_date=current_date,
                net_asset_value=(
                    net_equity_snapshots[current_date][0]
                    if current_date in net_equity_snapshots
                    else None
                ),
                quality_status=(
                    net_equity_snapshots[current_date][1]
                    if current_date in net_equity_snapshots
                    else None
                ),
                is_expected_market_closure=(
                    net_equity_snapshots[current_date][2]
                    if current_date in net_equity_snapshots
                    else self._is_expected_market_closure(current_date)
                ),
            )
            for offset in range(
                (snapshot.snapshot_date - STOCK_NET_EQUITY_HISTORY_START).days + 1
            )
            for current_date in (
                STOCK_NET_EQUITY_HISTORY_START + timedelta(days=offset),
            )
        )
        quoted_positions = tuple(
            self._position(
                item,
                names.get(item.holding_id, item.symbol),
                contribution_by_holding[item.holding_id].profit_loss,
                contribution_by_holding[item.holding_id].return_percentage,
                contribution_by_holding[item.holding_id].portfolio_profit_loss_share,
            )
            for item in sorted(
                persisted, key=lambda value: (value.market.value, value.symbol)
            )
        )
        quoted_ids = {item.holding_id for item in persisted}
        unavailable_positions = tuple(
            DailyEmailPosition(
                symbol=item.symbol,
                name=names[item.id],
                quantity=item.quantity,
                average_cost=item.average_cost,
                close_price=None,
                daily_return=None,
                market_value=None,
                unrealized_pnl=None,
                unrealized_return=None,
                portfolio_weight=None,
                daily_profit_loss=None,
                daily_profit_loss_percentage=None,
                daily_profit_loss_share=None,
                market=item.market,
                native_currency=item.currency,
            )
            for item in holdings
            if item.quantity > 0 and item.id not in quoted_ids
        )
        positions = tuple(
            sorted(
                (*quoted_positions, *unavailable_positions),
                key=lambda value: (value.market.value, value.symbol),
            )
        )
        sections = (
            self._section_builder.execute(
                snapshot.snapshot_date,
                persisted,
                daily_performance.profit_loss,
                total_market_value=snapshot.total_market_value,
                net_asset_value=snapshot.net_asset_value,
                liability_ratio=snapshot.leverage_ratio,
                dividend_as_of=accounting_limit or snapshot.snapshot_date,
            )
            if self._section_builder is not None
            else DailyReportSections()
        )
        annual_performance, annual_warning = self._annual_performance(
            accounting_limit or snapshot.snapshot_date,
            snapshot.snapshot_date,
        )
        return DailyEmailReport(
            snapshot.snapshot_date,
            verified_source_date,
            snapshot.total_market_value,
            snapshot.total_cost_basis,
            snapshot.total_unrealized_pnl,
            snapshot.total_return,
            snapshot.total_liabilities,
            snapshot.net_asset_value,
            snapshot.leverage_ratio,
            daily_performance.profit_loss,
            daily_performance.return_percentage,
            history,
            positions,
            sections,
            annual_performance,
            annual_warning,
            net_equity_history,
        )

    def _annual_performance(
        self, accounting_limit: date, valuation_date: date
    ) -> tuple[DailyEmailAnnualPerformance | None, str | None]:
        if self._annual_snapshots is None or self._annual_pnl is None:
            return None, "Annual P/L data is unavailable for this report."
        snapshot_history = sorted(
            (
                item
                for item in self._annual_snapshots.list_for_year(accounting_limit.year)
                if item.snapshot_date <= accounting_limit
            ),
            key=lambda item: item.snapshot_date,
        )
        candidates = [
            item for item in snapshot_history if item.valuation_date == valuation_date
        ]
        if not candidates:
            return (
                None,
                "Annual P/L data is unavailable for the report's accounting "
                "and valuation dates.",
            )
        snapshot = candidates[-1]
        realized = self._annual_pnl.realized_performance(as_of=snapshot.snapshot_date)
        return (
            DailyEmailAnnualPerformance(
                snapshot,
                realized,
                self._annual_pnl.realized_pnl_by_symbol(as_of=snapshot.snapshot_date),
                self._annual_pnl.realized_performance_history(
                    year=snapshot.year, through=snapshot.snapshot_date
                ),
            ),
            None,
        )

    @staticmethod
    def _position(
        value: PositionSnapshot,
        name: str,
        daily_profit_loss: Decimal,
        daily_profit_loss_percentage: Decimal,
        daily_profit_loss_share: Decimal | None,
    ) -> DailyEmailPosition:
        return DailyEmailPosition(
            value.symbol,
            name,
            value.quantity,
            value.average_cost,
            value.close_price,
            value.daily_return,
            value.market_value,
            value.unrealized_pnl,
            value.unrealized_return,
            value.portfolio_weight,
            daily_profit_loss,
            daily_profit_loss_percentage,
            daily_profit_loss_share,
            value.market,
            value.native_currency,
            value.quote_date,
            value.fx_rate,
            value.fx_rate_date,
        )
