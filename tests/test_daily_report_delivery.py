"""Offline tests for daily portfolio report delivery."""

import json
import re
import smtplib
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from http.client import IncompleteRead
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from database.schema import initialize_schema
from domain import (
    AnnualPnlSnapshot,
    AnnualRealizedPerformance,
    Currency,
    DailyReportSections,
    DailySnapshot,
    DividendCalendarItem,
    DividendCalendarSection,
    HistoricalStockNetEquity,
    Holding,
    Market,
    PositionSnapshot,
    RealizedPnlBySymbol,
    StockNetEquityQuality,
    TransactionSummaryItem,
    TransactionSummarySection,
)
from market_calendar import MarketAvailability, MarketCalendarUnavailableError
from market_data import ProviderDataError
from market_data.transport import UrllibJSONDocumentTransport
from pams.application import (
    DailyReportDeliveryError,
    DailyReportSendResult,
    DailyReportSnapshotMissingError,
    DailyReportValuationIncompleteError,
    SendDailyReportUseCase,
)
from pams.application.dto import UpdateMode
from pams.application.send_daily_report import (
    STOCK_NET_EQUITY_HISTORY_START,
    DailyEmailHistoryPoint,
    EmailEnvelope,
    InlineImage,
    StockNetEquityHistoryPoint,
)
from pams.delivery import DailyEmailReportRenderer, SMTPEmailTransport
from pams.delivery.rendering import (
    DAILY_PNL_LOSS_BAR,
    DAILY_PNL_PROFIT_BAR,
    PORTFOLIO_TREND_SERIES,
    _daily_pnl_bar_specs,
    _first_sustained_net_equity_breakthrough,
    _monday_ticks,
    _monthly_ticks,
    _net_equity_chart_segments,
    _net_equity_milestones,
    _net_equity_y_axis_ticks,
)
from repositories import SQLiteReportDeliveryRepository


def snapshot(
    snapshot_date: date = date(2026, 7, 22),
    *,
    market_value: str = "1200",
    net_asset_value: str = "1100",
) -> DailySnapshot:
    return DailySnapshot(
        snapshot_date=snapshot_date,
        total_market_value=Decimal(market_value),
        total_cost_basis=Decimal("1000"),
        total_unrealized_pnl=Decimal("200"),
        total_liabilities=Decimal("100"),
        net_asset_value=Decimal(net_asset_value),
        leverage_ratio=Decimal("0.0833333333"),
        high_water_mark=Decimal("1100"),
        drawdown=Decimal("0"),
    )


def positions() -> list[PositionSnapshot]:
    return [
        PositionSnapshot(
            snapshot_date=date(2026, 7, 22),
            holding_id="h1",
            symbol="2330",
            quantity=Decimal("2"),
            average_cost=Decimal("400"),
            close_price=Decimal("500"),
            cost_basis=Decimal("800"),
            market_value=Decimal("1000"),
            unrealized_pnl=Decimal("200"),
            unrealized_return=Decimal("0.25"),
            portfolio_weight=Decimal("0.8333333333"),
            daily_value_change=Decimal("20"),
            daily_return=Decimal("0.02"),
        ),
        PositionSnapshot(
            snapshot_date=date(2026, 7, 22),
            holding_id="h2",
            symbol="8299",
            quantity=Decimal("2"),
            average_cost=Decimal("100"),
            close_price=Decimal("100"),
            cost_basis=Decimal("200"),
            market_value=Decimal("200"),
            unrealized_pnl=Decimal("0"),
            unrealized_return=Decimal("0"),
            portfolio_weight=Decimal("0.1666666667"),
            daily_value_change=Decimal("-10"),
            daily_return=Decimal("-0.05"),
        ),
    ]


class UpdateStub:
    def __init__(self) -> None:
        self.calls: list[tuple[date | None, bool, bool]] = []

    def execute(
        self,
        requested_date: date | None = None,
        *,
        dry_run: bool = False,
        force: bool = False,
    ) -> object:
        self.calls.append((requested_date, dry_run, force))
        resolved = requested_date or date(2026, 7, 22)
        return type(
            "Update",
            (),
            {
                "requested_date": resolved,
                "verified_source_date": resolved,
            },
        )()


class SnapshotStub:
    def __init__(
        self,
        value: DailySnapshot | None = None,
        history: list[DailySnapshot] | None = None,
    ) -> None:
        self.value = value
        self.history = history if history is not None else ([value] if value else [])

    def get_latest(self) -> DailySnapshot | None:
        return self.value

    def get_by_date(self, report_date: date) -> DailySnapshot | None:
        return (
            self.value
            if self.value and self.value.snapshot_date == report_date
            else None
        )

    def list_between_dates(self, start: date, end: date) -> list[DailySnapshot]:
        return [item for item in self.history if start <= item.snapshot_date <= end]


class PositionStub:
    def __init__(self, values: list[PositionSnapshot] | None = None) -> None:
        self.values = values if values is not None else positions()

    def list_by_date(self, report_date: date) -> list[PositionSnapshot]:
        return [item for item in self.values if item.snapshot_date == report_date]

    def list_between_dates(self, start: date, end: date) -> list[PositionSnapshot]:
        return [item for item in self.values if start <= item.snapshot_date <= end]


class HoldingStub:
    def __init__(self, values: list[Holding] | None = None) -> None:
        self.values = values or [
            Holding(
                id="h1",
                symbol="2330",
                name="TSMC",
                market=Market.TWSE,
                currency=Currency.TWD,
                quantity=Decimal("2"),
                average_cost=Decimal("400"),
            ),
            Holding(
                id="h2",
                symbol="8299",
                name="Phison",
                market=Market.TPEX,
                currency=Currency.TWD,
                quantity=Decimal("2"),
                average_cost=Decimal("100"),
            ),
        ]

    def list_all(self) -> list[Holding]:
        return self.values


class StockNetEquityHistoryStub:
    def __init__(self, values: list[HistoricalStockNetEquity]) -> None:
        self.values = values

    def list_between_dates(
        self, start: date, end: date
    ) -> list[HistoricalStockNetEquity]:
        return [item for item in self.values if start <= item.snapshot_date <= end]


class DeliveryStub:
    def __init__(self) -> None:
        self.status: str | None = None
        self.error: str | None = None
        self.manual: dict[str, str] = {}

    def claim(self, *_args: object) -> bool:
        kind = str(_args[0])
        if ":manual:" in kind:
            assert kind not in self.manual
            self.manual[kind] = "SENDING"
            return True
        if self.status in {"SENT", "SENDING"}:
            return False
        self.status = "SENDING"
        return True

    def mark_sent(self, *_args: object) -> None:
        kind = str(_args[0])
        if ":manual:" in kind:
            self.manual[kind] = "SENT"
            return
        self.status = "SENT"
        self.error = None

    def mark_failed(self, *_args: object) -> None:
        kind = str(_args[0])
        if ":manual:" in kind:
            self.manual[kind] = "FAILED"
            return
        self.status = "FAILED"
        self.error = str(_args[-1])


class TransportStub:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.messages: list[EmailEnvelope] = []

    def send(self, envelope: EmailEnvelope) -> None:
        if self.error:
            raise self.error
        self.messages.append(envelope)


class AssetStoreStub:
    def __init__(
        self,
        url: str = (
            "https://project.supabase.co/storage/v1/object/public/"
            "pams-report-assets/random-prefix/daily-report/"
            "2026-07-22/asset-change.png"
        ),
        error: Exception | None = None,
    ) -> None:
        self.url = url
        self.error = error
        self.calls: list[tuple[bytes, str, str]] = []

    def publish(self, content: bytes, content_type: str, object_name: str) -> str:
        self.calls.append((content, content_type, object_name))
        if self.error:
            raise self.error
        return self.url


class DividendRefreshStub:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[tuple[Market | None, date | None, date | None]] = []
        self.error = error

    def update(
        self,
        *,
        market: Market | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> object:
        self.calls.append((market, start_date, end_date))
        if self.error is not None:
            raise self.error
        return object()


def use_case(
    *,
    value: DailySnapshot | None = None,
    delivery: DeliveryStub | None = None,
    transport: TransportStub | None = None,
    history: list[DailySnapshot] | None = None,
    position_values: list[PositionSnapshot] | None = None,
    asset_store: AssetStoreStub | None = None,
    stock_history: list[HistoricalStockNetEquity] | None = None,
    is_non_trading_day: Callable[[date], bool] | None = None,
    holding_values: list[Holding] | None = None,
    dividend_events: DividendRefreshStub | None = None,
) -> tuple[SendDailyReportUseCase, UpdateStub, DeliveryStub, TransportStub]:
    update = UpdateStub()
    deliveries = delivery or DeliveryStub()
    email = transport or TransportStub()
    return (
        SendDailyReportUseCase(
            update,  # type: ignore[arg-type]
            SnapshotStub(value, history),  # type: ignore[arg-type]
            PositionStub(position_values),  # type: ignore[arg-type]
            HoldingStub(holding_values),  # type: ignore[arg-type]
            deliveries,
            DailyEmailReportRenderer(),
            email,
            "sender@example.com",
            "recipient@example.com",
            asset_store,
            today=lambda: date(2026, 7, 23),
            stock_net_equity_history=StockNetEquityHistoryStub(stock_history or []),
            is_non_trading_day=is_non_trading_day,
            dividend_events=dividend_events,
        ),
        update,
        deliveries,
        email,
    )


def test_daily_report_refreshes_active_holding_dividends_for_report_year() -> None:
    dividends = DividendRefreshStub()
    case, _, _, _ = use_case(value=snapshot(), dividend_events=dividends)

    result = case.execute(requested_date=date(2026, 7, 22))

    assert result.status == "sent"
    assert dividends.calls == [(None, date(2026, 1, 1), date(2026, 12, 31))]


def test_daily_report_dry_run_does_not_persist_dividend_refresh() -> None:
    dividends = DividendRefreshStub()
    case, _, _, _ = use_case(value=snapshot(), dividend_events=dividends)

    result = case.execute(requested_date=date(2026, 7, 22), dry_run=True)

    assert result.status == "dry_run"
    assert dividends.calls == []


def test_daily_report_uses_persisted_dividends_when_provider_is_unavailable() -> None:
    dividends = DividendRefreshStub(ProviderDataError("TWSE unavailable"))
    case, _, _, transport = use_case(value=snapshot(), dividend_events=dividends)

    result = case.execute(requested_date=date(2026, 7, 22))

    assert result.status == "sent"
    assert len(transport.messages) == 1


def live_date_case(
    *,
    live_date: date,
    persisted_dates: tuple[date, ...],
    force: bool = False,
    report_day: date | None = None,
) -> tuple[DailyReportSendResult, list[tuple[date | None, bool, bool]], TransportStub]:
    snapshots_by_date = {
        value: snapshot(value, market_value="1200", net_asset_value="1100")
        for value in persisted_dates
    }
    calls: list[tuple[date | None, bool, bool]] = []

    class LiveUpdate:
        def execute(
            self,
            requested_date: date | None = None,
            *,
            dry_run: bool = False,
            force: bool = False,
        ) -> object:
            calls.append((requested_date, dry_run, force))
            if not dry_run and (force or live_date not in snapshots_by_date):
                snapshots_by_date[live_date] = snapshot(live_date)
            return type(
                "Update",
                (),
                {
                    "requested_date": live_date,
                    "verified_source_date": live_date,
                },
            )()

    class LiveSnapshots:
        def get_latest(self) -> DailySnapshot | None:
            return max(
                snapshots_by_date.values(),
                key=lambda item: item.snapshot_date,
                default=None,
            )

        def get_by_date(self, report_date: date) -> DailySnapshot | None:
            return snapshots_by_date.get(report_date)

        def list_between_dates(self, start: date, end: date) -> list[DailySnapshot]:
            return sorted(
                (
                    value
                    for value in snapshots_by_date.values()
                    if start <= value.snapshot_date <= end
                ),
                key=lambda value: value.snapshot_date,
            )

    class LivePositions:
        def list_by_date(self, report_date: date) -> list[PositionSnapshot]:
            return [
                value.model_copy(update={"snapshot_date": report_date})
                for value in positions()
            ]

        def list_between_dates(self, start: date, end: date) -> list[PositionSnapshot]:
            return [
                value.model_copy(update={"snapshot_date": report_date})
                for report_date in sorted(snapshots_by_date)
                if start <= report_date <= end
                for value in positions()
            ]

    transport = TransportStub()
    case = SendDailyReportUseCase(
        LiveUpdate(),  # type: ignore[arg-type]
        LiveSnapshots(),  # type: ignore[arg-type]
        LivePositions(),  # type: ignore[arg-type]
        HoldingStub(),  # type: ignore[arg-type]
        DeliveryStub(),
        DailyEmailReportRenderer(),
        transport,
        "sender@example.com",
        "recipient@example.com",
        today=lambda: report_day or live_date,
    )
    return case.execute(force=force), calls, transport


def test_portfolio_summary_omits_expected_annual_dividend_card_and_text() -> None:
    case, _, _, _ = use_case(value=snapshot())
    report = case._build_report(snapshot(), date(2026, 7, 22))
    item = DividendCalendarItem(
        symbol="2330",
        name="TSMC",
        ex_dividend_date=date(2026, 3, 17),
        record_date=None,
        payment_date=date(2026, 4, 9),
        event="Cash dividend",
        dividend_per_share=Decimal("6"),
        eligible_quantity=Decimal("1000"),
        estimated_cash_dividend=Decimal("6000"),
        calculated_cash_dividend=Decimal("6000"),
        status="Payment Date Reached",
        source_status="official",
    )
    sections = DailyReportSections(
        dividend_calendar=DividendCalendarSection(
            items=(item,),
            estimated_annual_dividend=Decimal("9000"),
            payment_date_reached=Decimal("6000"),
        )
    )
    rendered = DailyEmailReportRenderer().render(replace(report, sections=sections))
    summary_html = rendered.html.split(
        '<h2 style="font-size:18px">Portfolio Summary</h2>', 1
    )[1].split('<h2 style="font-size:18px">Portfolio Trend</h2>', 1)[0]
    summary_text = rendered.plain_text.split("Portfolio Summary\n", 1)[1].split(
        "\n\nPortfolio Trend", 1
    )[0]
    assert "Expected Annual Dividend" not in summary_html
    assert "Expected Annual Dividend" not in summary_text
    assert "Taiwan Holdings" not in summary_html
    assert "US Holdings" not in summary_html
    assert "Taiwan Holdings" not in summary_text
    assert "US Holdings" not in summary_text
    width_wrapper = rendered.html.split(
        '<table role="presentation" class="pams-report-width pams-wide-tables"',
        maxsplit=1,
    )[1].rsplit("</td></tr></table>\n</div></body>", maxsplit=1)[0]
    assert ">Today's Contributors</h2>" in width_wrapper
    assert ">Holdings</h2>" in width_wrapper
    assert ">Dividend Calendar</h2>" in width_wrapper
    assert width_wrapper.count('class="pams-responsive-table"') == 2


def test_portfolio_summary_preserves_fixed_three_column_grid_on_mobile() -> None:
    case, _, _, _ = use_case(value=snapshot())
    report = case._build_report(snapshot(), date(2026, 7, 22))

    rendered = DailyEmailReportRenderer().render(report)

    table = rendered.html.split(
        '<table role="presentation" class="pams-portfolio-summary"', 1
    )[1].split("</table>", 1)[0]
    rows = table.split("<tr>")[1:]
    assert len(rows) == 3
    assert all(row.count("<td") == 3 for row in rows)
    assert "Today&#x27;s P/L" in rows[0]
    assert "Today&#x27;s P/L %" in rows[0]
    assert 'class="pams-summary-empty"' in rows[0]
    assert rows[0].index("Today&#x27;s P/L") < rows[0].index("Today&#x27;s P/L %")
    assert "Total stock market value" in rows[1]
    assert "Total unrealized P/L" in rows[1]
    assert "Total return" in rows[1]
    assert (
        rows[1].index("Total stock market value")
        < rows[1].index("Total unrealized P/L")
        < rows[1].index("Total return")
    )
    assert "Net stock equity" in rows[2]
    assert "Liabilities" in rows[2]
    assert "Liability ratio" in rows[2]
    assert (
        rows[2].index("Net stock equity")
        < rows[2].index("Liabilities")
        < rows[2].index("Liability ratio")
    )
    assert "table-layout:fixed" in table
    assert ".pams-summary-card { display:block" not in rendered.html
    assert "Position count" not in table
    assert "Position count" not in rendered.plain_text


def test_automatic_report_uses_newer_live_date_than_persisted_snapshot() -> None:
    result, calls, transport = live_date_case(
        live_date=date(2026, 7, 27),
        persisted_dates=(date(2026, 7, 24),),
    )

    assert result.report_date == date(2026, 7, 27)
    assert calls == [(None, False, False)]
    assert "Report date: 2026-07-27" in transport.messages[0].plain_text


def test_forced_automatic_report_rebuilds_and_sends_live_date() -> None:
    result, calls, transport = live_date_case(
        live_date=date(2026, 7, 27),
        persisted_dates=(date(2026, 7, 24), date(2026, 7, 27)),
        force=True,
    )

    assert result.report_date == date(2026, 7, 27)
    assert calls == [(None, False, True)]
    assert "Report date: 2026-07-27" in transport.messages[0].plain_text


def test_weekend_report_uses_today_and_labels_prior_market_date() -> None:
    result, calls, transport = live_date_case(
        live_date=date(2026, 7, 24),
        persisted_dates=(date(2026, 7, 24),),
        report_day=date(2026, 7, 25),
    )

    assert result.report_date == date(2026, 7, 25)
    assert calls == [(None, False, False)]
    assert "Report date: 2026-07-25" in transport.messages[0].plain_text
    assert "Verified market source date: 2026-07-24" in transport.messages[0].plain_text


def test_failed_live_date_resolution_prevents_report_delivery() -> None:
    class FailingUpdate:
        def execute(self, *_args: object, **_kwargs: object) -> object:
            raise ProviderDataError("TWSE live date resolution failed")

    transport = TransportStub()
    case = SendDailyReportUseCase(
        FailingUpdate(),  # type: ignore[arg-type]
        SnapshotStub(snapshot(date(2026, 7, 24))),  # type: ignore[arg-type]
        PositionStub(),  # type: ignore[arg-type]
        HoldingStub(),  # type: ignore[arg-type]
        DeliveryStub(),
        DailyEmailReportRenderer(),
        transport,
        "sender@example.com",
        "recipient@example.com",
    )

    with pytest.raises(ProviderDataError, match="live date resolution failed"):
        case.execute()
    assert transport.messages == []


def _temporary_calendar_failure(
    *, twse_date: date | None = None, tpex_date: date | None = None
) -> MarketCalendarUnavailableError:
    return MarketCalendarUnavailableError(
        MarketAvailability(
            twse_date=twse_date,
            tpex_date=tpex_date,
            twse_source="live_provider" if twse_date else "unavailable",
            tpex_source="live_provider" if tpex_date else "unavailable",
            twse_error=None if twse_date else "TemporaryProviderUnavailableError",
            tpex_error=None if tpex_date else "TemporaryProviderUnavailableError",
        )
    )


def test_complete_same_date_snapshot_sends_without_live_calendar_dependency() -> None:
    class UnexpectedUpdate:
        def execute(self, *_args: object, **_kwargs: object) -> object:
            raise AssertionError("live calendar must not be required")

    transport = TransportStub()
    case = SendDailyReportUseCase(
        UnexpectedUpdate(),  # type: ignore[arg-type]
        SnapshotStub(snapshot()),  # type: ignore[arg-type]
        PositionStub(),  # type: ignore[arg-type]
        HoldingStub(),  # type: ignore[arg-type]
        DeliveryStub(),
        DailyEmailReportRenderer(),
        transport,
        "sender@example.com",
        "recipient@example.com",
        today=lambda: date(2026, 7, 22),
    )

    result = case.execute()

    assert result.status == "sent"
    assert result.report_date == date(2026, 7, 22)
    assert len(transport.messages) == 1


@pytest.mark.parametrize(
    ("twse_date", "tpex_date"),
    ((date(2026, 7, 23), None), (None, date(2026, 7, 23))),
)
def test_one_transient_source_reports_today_with_previous_market_date(
    twse_date: date | None,
    tpex_date: date | None,
) -> None:
    class FailingUpdate:
        def execute(self, *_args: object, **_kwargs: object) -> object:
            raise _temporary_calendar_failure(twse_date=twse_date, tpex_date=tpex_date)

    transport = TransportStub()
    case = SendDailyReportUseCase(
        FailingUpdate(),  # type: ignore[arg-type]
        SnapshotStub(snapshot()),  # type: ignore[arg-type]
        PositionStub(),  # type: ignore[arg-type]
        HoldingStub(),  # type: ignore[arg-type]
        DeliveryStub(),
        DailyEmailReportRenderer(),
        transport,
        "sender@example.com",
        "recipient@example.com",
        today=lambda: date(2026, 7, 23),
    )

    result = case.execute()

    assert result.report_date == date(2026, 7, 23)
    assert "Report date: 2026-07-23" in transport.messages[0].plain_text
    assert "Verified market source date: 2026-07-22" in transport.messages[0].plain_text
    assert (
        "Using complete persisted valuation from 2026-07-22"
        in transport.messages[0].plain_text
    )
    assert "Market data warning" in transport.messages[0].html


def test_both_transient_sources_use_complete_persisted_snapshot() -> None:
    class FailingUpdate:
        def execute(self, *_args: object, **_kwargs: object) -> object:
            raise _temporary_calendar_failure()

    transport = TransportStub()
    case = SendDailyReportUseCase(
        FailingUpdate(),  # type: ignore[arg-type]
        SnapshotStub(snapshot()),  # type: ignore[arg-type]
        PositionStub(),  # type: ignore[arg-type]
        HoldingStub(),  # type: ignore[arg-type]
        DeliveryStub(),
        DailyEmailReportRenderer(),
        transport,
        "sender@example.com",
        "recipient@example.com",
        today=lambda: date(2026, 7, 23),
    )

    assert case.execute().status == "sent"
    assert len(transport.messages) == 1


def test_both_transient_sources_without_safe_snapshot_fail_explicitly() -> None:
    class FailingUpdate:
        def execute(self, *_args: object, **_kwargs: object) -> object:
            raise _temporary_calendar_failure()

    case = SendDailyReportUseCase(
        FailingUpdate(),  # type: ignore[arg-type]
        SnapshotStub(),  # type: ignore[arg-type]
        PositionStub(),  # type: ignore[arg-type]
        HoldingStub(),  # type: ignore[arg-type]
        DeliveryStub(),
        DailyEmailReportRenderer(),
        TransportStub(),
        "sender@example.com",
        "recipient@example.com",
        today=lambda: date(2026, 7, 23),
    )

    with pytest.raises(DailyReportSnapshotMissingError, match="no complete persisted"):
        case.execute()


def test_scheduled_report_succeeds_after_transient_tpex_read_failure() -> None:
    payload = json.dumps({"date": "20260722"}).encode()
    calls = 0

    class Response:
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return payload

    def open_request(_request: object, *, timeout: float) -> Response:
        nonlocal calls
        assert timeout == 15
        calls += 1
        if calls == 1:
            raise IncompleteRead(payload[:5])
        return Response()

    market_transport = UrllibJSONDocumentTransport(
        provider_name="TPEx",
        opener=open_request,
        sleeper=lambda _delay: None,
        jitter=lambda: 0,
    )

    class RetryingUpdate(UpdateStub):
        def execute(
            self,
            requested_date: date | None = None,
            *,
            dry_run: bool = False,
            force: bool = False,
        ) -> object:
            market_transport.get_document("https://www.tpex.org.tw/official")
            return super().execute(requested_date, dry_run=dry_run, force=force)

    email_transport = TransportStub()
    case = SendDailyReportUseCase(
        RetryingUpdate(),  # type: ignore[arg-type]
        SnapshotStub(snapshot()),  # type: ignore[arg-type]
        PositionStub(),  # type: ignore[arg-type]
        HoldingStub(),  # type: ignore[arg-type]
        DeliveryStub(),
        DailyEmailReportRenderer(),
        email_transport,
        "sender@example.com",
        "recipient@example.com",
    )

    result = case.execute()

    assert result.status == "sent"
    assert calls == 2
    assert len(email_transport.messages) == 1


def test_html_and_plain_text_contain_correct_persisted_figures() -> None:
    case, _, _, transport = use_case(value=snapshot())
    result = case.execute(date(2026, 7, 22))
    message = transport.messages[0]
    assert result.status == "sent"
    assert "Total stock market value: NT$1,200" in message.plain_text
    assert "Total return: +20.00%" in message.plain_text
    assert "TSMC" in message.plain_text
    assert "<html>" in message.html
    assert "Today's Contributors" in message.html
    assert "Share of Net P/L" not in message.html
    assert "Share of net daily P/L" not in message.plain_text
    assert message.html.index("Portfolio Summary") < message.html.index(
        "Portfolio Trend"
    )
    assert message.html.index("Portfolio Trend") < message.html.index(
        "Today's Contributors"
    )
    assert message.html.index("Today's Contributors") < message.html.index(
        ">Holdings</h2>"
    )
    assert message.plain_text.index("Portfolio Summary") < message.plain_text.index(
        "Portfolio Trend"
    )


def test_transaction_summary_precedes_contributors_in_html_and_plain_text() -> None:
    case, _, _, _ = use_case(value=snapshot())
    report = case._build_report(snapshot(), date(2026, 7, 22))
    transaction = TransactionSummaryItem(
        transaction_type="buy",
        symbol="0050",
        name="元大台灣50",
        market="TWSE",
        quantity=Decimal("200"),
        price=Decimal("107.25"),
        gross_amount=Decimal("21450"),
        fees=Decimal("8"),
        taxes=Decimal("0"),
        net_cash_impact=Decimal("-21458"),
    )
    rendered = DailyEmailReportRenderer().render(
        replace(
            report,
            sections=replace(
                report.sections,
                transactions=TransactionSummarySection(
                    items=(transaction,), total_buy_fees=Decimal("8")
                ),
            ),
        )
    )

    assert rendered.html.count("Transaction Summary") == 1
    assert rendered.html.index("Transaction Summary") < rendered.html.index(
        "Today's Contributors"
    )
    assert rendered.plain_text.count("Transaction Summary") == 1
    assert rendered.plain_text.index("Transaction Summary") < rendered.plain_text.index(
        "Today's Contributors"
    )


def test_final_annual_performance_section_uses_persisted_dates_and_values() -> None:
    prior_annual_snapshot = AnnualPnlSnapshot(
        snapshot_date=date(2026, 7, 21),
        valuation_date=date(2026, 7, 21),
        year=2026,
        realized_pnl_ytd=Decimal("80"),
        unrealized_pnl=Decimal("-40"),
        dividend_income_ytd=Decimal("20"),
        financing_cost_ytd=Decimal("20"),
        other_cost_ytd=Decimal("10"),
        total_pnl_ytd=Decimal("30"),
    )
    annual_snapshot = AnnualPnlSnapshot(
        snapshot_date=date(2026, 7, 23),
        valuation_date=date(2026, 7, 22),
        year=2026,
        realized_pnl_ytd=Decimal("100"),
        unrealized_pnl=Decimal("-50"),
        dividend_income_ytd=Decimal("20"),
        financing_cost_ytd=Decimal("30"),
        other_cost_ytd=Decimal("10"),
        total_pnl_ytd=Decimal("30"),
    )

    class AnnualSnapshots:
        def __init__(self) -> None:
            self.rows = (prior_annual_snapshot, annual_snapshot)

        def list_for_year(self, year: int) -> list[AnnualPnlSnapshot]:
            return [item for item in self.rows if item.year == year]

        def list_between_dates(self, start: date, end: date) -> list[AnnualPnlSnapshot]:
            return [item for item in self.rows if start <= item.snapshot_date <= end]

    class AnnualPnl:
        def __init__(self) -> None:
            self.mutations = 0

        def ensure(self, *_args: object, **_kwargs: object) -> AnnualPnlSnapshot:
            return annual_snapshot

        def realized_pnl_by_symbol(
            self, *, as_of: date
        ) -> tuple[RealizedPnlBySymbol, ...]:
            assert as_of == date(2026, 7, 23)
            return (
                RealizedPnlBySymbol("2330", "TWSE", Decimal("125")),
                RealizedPnlBySymbol("8299", "TPEx", Decimal("-25")),
            )

        def realized_performance(self, *, as_of: date) -> AnnualRealizedPerformance:
            assert as_of == date(2026, 7, 23)
            return AnnualRealizedPerformance(
                as_of,
                date(2026, 7, 22),
                2026,
                Decimal("100"),
                Decimal("20"),
                Decimal("20"),
                Decimal("10"),
                Decimal("10"),
                Decimal("80"),
            )

        def realized_performance_history(
            self, *, year: int, through: date
        ) -> tuple[AnnualRealizedPerformance, ...]:
            assert year == 2026
            assert through == date(2026, 7, 23)
            return (
                AnnualRealizedPerformance(
                    date(2026, 7, 21),
                    date(2026, 7, 21),
                    2026,
                    Decimal("80"),
                    Decimal("20"),
                    Decimal("10"),
                    Decimal("10"),
                    Decimal("10"),
                    Decimal("70"),
                ),
                self.realized_performance(as_of=through),
            )

    annual = AnnualPnl()
    repository = AnnualSnapshots()
    transport = TransportStub()
    asset_store = AssetStoreStub()
    case = SendDailyReportUseCase(
        UpdateStub(),  # type: ignore[arg-type]
        SnapshotStub(snapshot()),  # type: ignore[arg-type]
        PositionStub(),  # type: ignore[arg-type]
        HoldingStub(),  # type: ignore[arg-type]
        DeliveryStub(),
        DailyEmailReportRenderer(),
        transport,
        "sender@example.com",
        "recipient@example.com",
        today=lambda: date(2026, 7, 23),
        asset_store=asset_store,
        annual_pnl=annual,  # type: ignore[arg-type]
        annual_snapshots=repository,  # type: ignore[arg-type]
    )

    case.execute()

    message = transport.messages[0]
    legacy_transport = TransportStub()
    legacy_case = SendDailyReportUseCase(
        UpdateStub(),  # type: ignore[arg-type]
        SnapshotStub(snapshot()),  # type: ignore[arg-type]
        PositionStub(),  # type: ignore[arg-type]
        HoldingStub(),  # type: ignore[arg-type]
        DeliveryStub(),
        DailyEmailReportRenderer(),
        legacy_transport,
        "sender@example.com",
        "recipient@example.com",
        today=lambda: date(2026, 7, 23),
    )
    legacy_case.execute()
    legacy_message = legacy_transport.messages[0]

    annual_marker = '<div class="pams-annual-performance"'
    existing_html, annual_html = message.html.split(annual_marker, 1)
    legacy_existing_html, _ = legacy_message.html.split(annual_marker, 1)
    assert existing_html == legacy_existing_html
    assert message.inline_images == legacy_message.inline_images
    assert len(asset_store.calls) == 1
    chart_content, chart_type, chart_name = asset_store.calls[0]
    assert chart_content.startswith(b"\x89PNG")
    assert chart_type == "image/png"
    assert chart_name == ("daily-report/2026-07-23/pams-realized-total-pnl-ytd.png")
    assert "pams-ytd-composition-chart" not in existing_html
    assert "pams-realized-symbol-chart" not in existing_html
    assert "pams-ytd-composition-chart" not in annual_html
    assert "pams-realized-symbol-chart" in annual_html
    assert "2026 年度投資績效（YTD）" in message.html
    summary_html = annual_html.split("pams-annual-metrics", 1)[0]
    assert "Accounting Date:" not in summary_html
    assert "Valuation Date:" not in summary_html
    for label, amount in (
        ("Realized Trading P/L YTD", "+NT$100"),
        ("Dividend Income YTD", "+NT$20"),
        ("Margin Financing Interest YTD", "-NT$20"),
        ("Stock Pledge Interest YTD", "-NT$10"),
        ("Buy Brokerage Fees YTD", "-NT$10"),
        ("Realized Total P/L YTD", "+NT$80"),
    ):
        assert label in annual_html
        assert amount in annual_html
        assert f"{label}: {amount}" in message.plain_text
    assert "Unrealized P/L" not in annual_html
    assert "Financing Cost YTD" not in annual_html
    assert "Other Cost YTD" not in annual_html
    assert "YTD P/L Composition" not in annual_html
    assert annual_html.count('role="img"') == 1
    assert 'class="pams-ytd-composition-chart"' not in message.html
    assert "pams-realized-total-pnl-ytd-chart" in annual_html
    assert 'class="pams-realized-symbol-chart"' in message.html
    total_chart = annual_html.split("pams-realized-total-pnl-ytd-chart", 1)[1].split(
        '<h3 style="font-size:16px', 1
    )[0]
    assert 'data-chart-type="line"' in total_chart
    assert 'data-series="Realized Total P/L YTD"' in total_chart
    assert 'data-latest-label="+NT$80"' in total_chart
    assert f'src="{asset_store.url}"' in total_chart
    assert "2026-07-21 | +NT$70" in message.plain_text
    assert "2026-07-23 | +NT$80" in message.plain_text
    assert "Unrealized P/L" not in total_chart
    assert "Dividend Income" not in total_chart
    assert "Financing Cost" not in total_chart
    assert "Other Cost" not in total_chart
    dividend_row = annual_html.split("Dividend Income YTD", 1)[1].split("</tr>", 1)[0]
    assert "+NT$20" in dividend_row
    assert "color:#2563eb" in dividend_row
    assert annual_html.index('class="pams-annual-metrics"') < annual_html.index(
        "pams-realized-total-pnl-ytd-chart"
    )
    assert annual_html.index("pams-realized-total-pnl-ytd-chart") < annual_html.index(
        'class="pams-realized-symbol-chart"'
    )
    assert message.html.index("TWSE 2330") < message.html.index("TPEx 8299")
    assert "#b91c1c" in message.html
    assert "#15803d" in message.html
    assert "Portfolio Summary" in message.html
    assert "Portfolio Trend" in message.html
    assert "Today's Contributors" in message.html
    assert ">Holdings</h2>" in message.html
    assert message.html.index("2026 年度投資績效（YTD）") > message.html.index(
        ">Holdings</h2>"
    )
    assert "各股票 YTD 已實現損益" in message.plain_text
    assert "TWSE | 2330 | +NT$125" in message.plain_text
    assert repository.rows == (prior_annual_snapshot, annual_snapshot)
    assert annual.mutations == 0


def test_symbol_only_holding_name_uses_existing_security_catalog() -> None:
    report_date = date(2026, 7, 22)
    holding = Holding(
        id="holding-ledger-twse-twd-2059",
        symbol="2059",
        name="2059",
        market=Market.TWSE,
        currency=Currency.TWD,
        quantity=Decimal("1"),
        average_cost=Decimal("10625"),
    )
    position = PositionSnapshot(
        snapshot_date=report_date,
        holding_id=holding.id,
        symbol="2059",
        quantity=Decimal("1"),
        average_cost=Decimal("10625"),
        close_price=Decimal("11000"),
        cost_basis=Decimal("10625"),
        market_value=Decimal("11000"),
        unrealized_pnl=Decimal("375"),
        unrealized_return=Decimal("0.03529411764705882352941176471"),
        portfolio_weight=Decimal("1"),
        daily_value_change=Decimal("100"),
        daily_return=Decimal("0.009174311926605504587155963303"),
    )
    value = snapshot(
        report_date, market_value="11000", net_asset_value="11000"
    ).model_copy(
        update={
            "total_cost_basis": Decimal("10625"),
            "total_unrealized_pnl": Decimal("375"),
            "total_liabilities": Decimal("0"),
            "leverage_ratio": Decimal("0"),
        }
    )
    case, _, _, _ = use_case(
        value=value,
        position_values=[position],
        holding_values=[holding],
    )

    rendered = DailyEmailReportRenderer().render(case._build_report(value, report_date))

    contributors = rendered.html.split(">Today's Contributors</h2>", 1)[1].split(
        ">Holdings</h2>", 1
    )[0]
    holdings = rendered.html.split(">Holdings</h2>", 1)[1].split("</table>", 1)[0]
    assert "川湖" in contributors
    assert "川湖" in holdings
    assert "2059" in contributors
    assert "2059" in holdings


def test_final_annual_performance_section_warns_when_data_is_unavailable() -> None:
    case, _, _, transport = use_case(value=snapshot())

    case.execute(date(2026, 7, 22))

    message = transport.messages[0]
    assert "年度投資績效（YTD）" in message.html
    assert "Annual P/L data is unavailable for this report." in message.html
    assert "Warning: Annual P/L data is unavailable for this report." in (
        message.plain_text
    )
    assert "pams-ytd-composition-chart" not in message.html


def test_positive_daily_profit_loss_uses_persisted_position_movements() -> None:
    case, _, _, transport = use_case(value=snapshot())

    case.execute(date(2026, 7, 22))

    message = transport.messages[0]
    assert "Amount: +NT$10" in message.plain_text
    assert "Percentage: +0.84%" in message.plain_text
    assert "+NT$10" in message.html
    assert "+0.84%" in message.html


def test_negative_daily_profit_loss_preserves_negative_sign() -> None:
    negative_positions = [
        item.model_copy(update={"daily_value_change": Decimal("-10")})
        for item in positions()
    ]
    case, _, _, transport = use_case(
        value=snapshot(), position_values=negative_positions
    )

    case.execute(date(2026, 7, 22))

    message = transport.messages[0]
    assert "Amount: -NT$20" in message.plain_text
    assert "Percentage: -1.64%" in message.plain_text


def test_position_daily_contributions_cover_positive_negative_and_zero() -> None:
    contribution_positions = [
        positions()[0].model_copy(
            update={
                "daily_value_change": Decimal("25"),
                "daily_return": Decimal("0.0256410256"),
            }
        ),
        positions()[1].model_copy(
            update={
                "daily_value_change": Decimal("-10"),
                "daily_return": Decimal("-0.0476190476"),
            }
        ),
        positions()[1].model_copy(
            update={
                "holding_id": "h3",
                "symbol": "ZERO",
                "daily_value_change": Decimal("0"),
                "daily_return": Decimal("0"),
            }
        ),
    ]
    case, _, _, transport = use_case(
        value=snapshot(), position_values=contribution_positions
    )

    case.execute(date(2026, 7, 22))

    text = transport.messages[0].plain_text
    assert "TWSE | 2330 | TSMC | N/A | +NT$25 | +2.56%" in text
    assert "TWSE | 8299 | Phison | N/A | -NT$10 | -4.76%" in text
    assert "TWSE | ZERO | ZERO | N/A | NT$0 | 0.00%" in text
    html = transport.messages[0].html
    contributors = html.split(">Today's Contributors</h2>", maxsplit=1)[1].split(
        "</table>", maxsplit=1
    )[0]
    assert 'color:#b91c1c;font-weight:600">+NT$25</td>' in contributors
    assert 'color:#15803d;font-weight:600">-NT$10</td>' in contributors
    assert 'color:#6b7280;font-weight:600">NT$0</td>' in contributors


def test_contributors_are_ranked_by_daily_profit_loss_descending() -> None:
    impact_positions = [
        positions()[0].model_copy(update={"daily_value_change": Decimal("5")}),
        positions()[1].model_copy(update={"daily_value_change": Decimal("-50")}),
    ]
    case, _, _, transport = use_case(value=snapshot(), position_values=impact_positions)

    case.execute(date(2026, 7, 22))

    contributor_section = transport.messages[0].plain_text.split(
        "Today's Contributors\n", maxsplit=1
    )[1]
    contributor_rows = contributor_section.split("\n")
    assert contributor_rows[1].startswith("1 | TWSE | 2330 | TSMC | N/A | +NT$5")
    assert contributor_rows[2].startswith("2 | TWSE | 8299 | Phison | N/A | -NT$50")


def test_holdings_omit_daily_pnl_columns_but_keep_unrealized_fields() -> None:
    case, _, _, transport = use_case(value=snapshot())

    case.execute(date(2026, 7, 22))

    message = transport.messages[0]
    plain_holdings = message.plain_text.split("Holdings\n", 1)[1]
    html_holdings = message.html.split(">Holdings</h2>", 1)[1]
    assert "Today's P/L" not in plain_holdings.split("\n", 1)[0]
    assert "Unrealized P/L" in plain_holdings.split("\n", 1)[0]
    assert "Return %" in plain_holdings.split("\n", 1)[0]
    assert ">Today&#x27;s P/L</th>" not in html_holdings
    assert ">Today&#x27;s P/L %</th>" not in html_holdings
    assert ">Unrealized P/L</th>" in html_holdings
    assert ">Return %</th>" in html_holdings


def test_html_holdings_uses_compact_non_scrolling_column_set() -> None:
    case, _, _, transport = use_case(value=snapshot())

    case.execute(date(2026, 7, 22))

    html = transport.messages[0].html
    holdings = html.split(">Holdings</h2>", maxsplit=1)[1].split(
        "</table>", maxsplit=1
    )[0]
    expected = (
        "Symbol",
        "Name",
        "Quantity",
        "Average Cost",
        "Close",
        "Unrealized P/L",
        "Return %",
        "Market Value",
    )
    assert all(f">{label}</th>" in holdings for label in expected)
    assert "Daily Change" not in holdings
    assert ">Return</th>" not in holdings
    assert ">Weight</th>" not in holdings
    assert "overflow-x:auto" not in holdings
    assert "word-break:keep-all" in holdings
    assert ">2</td>" in holdings
    assert ">NT$400</td>" in holdings
    assert ">NT$500</td>" in holdings
    assert "+NT$20</td>" not in holdings
    assert "NT$1,000</td>" in holdings
    assert "NT$1,000.00</td>" not in holdings
    assert "table-layout:auto" in holdings
    for label in (
        "Quantity",
        "Average Cost",
        "Close",
        "Unrealized P/L",
        "Return %",
        "Market Value",
    ):
        assert re.search(
            rf'<th style="[^"]*text-align:right[^"]*">{label}</th>', holdings
        )


def test_html_contributor_columns_and_readable_alignment_are_preserved() -> None:
    case, _, _, transport = use_case(value=snapshot())

    case.execute(date(2026, 7, 22))

    html = transport.messages[0].html
    contributors = html.split(">Today's Contributors</h2>", maxsplit=1)[1].split(
        "</table>", maxsplit=1
    )[0]
    for label in (
        "Rank",
        "Market",
        "Symbol",
        "Name",
        "Quote Date",
        "Today&#x27;s P/L",
        "Today&#x27;s P/L %",
    ):
        assert f">{label}</th>" in contributors
    assert "Share of Net P/L" not in contributors
    assert "font-size:14px" in contributors
    assert "text-align:right" in contributors
    assert "word-break:keep-all" in contributors
    assert re.search(
        r'<th style="[^"]*text-align:left[^"]*width:38%">Name</th>', contributors
    )
    assert "+NT$20</td>" in contributors
    assert "+NT$20.00</td>" not in contributors
    assert "Ranked by Today's P/L from highest to lowest." in html
    assert re.search(r'<th style="[^"]*text-align:right[^"]*">Rank</th>', contributors)

    contributor_table = html.split(
        '<table class="pams-canonical-report-table"', maxsplit=1
    )[1].split(">", maxsplit=1)[0]
    holdings_table = (
        html.split(
            '<h2 style="font-size:18px;margin-top:24px">Holdings</h2>', maxsplit=1
        )[1]
        .split('<table class="pams-canonical-report-table ', maxsplit=1)[1]
        .split(">", maxsplit=1)[0]
    )
    assert "width:100%" in contributor_table
    assert "width:100%" in holdings_table
    assert 'width="100%"' in contributor_table
    width_reference = (
        '<table role="presentation" class="pams-report-width pams-wide-tables" '
        'width="100%" style="border-collapse:collapse;width:100%;max-width:100%;'
        'table-layout:auto">'
    )
    wrapper_start = html.index(width_reference)
    contributors_start = html.index(">Today's Contributors</h2>")
    holdings_start = html.index(">Holdings</h2>")
    assert wrapper_start < contributors_start < holdings_start
    assert "white-space:nowrap" in html[holdings_start:]


def test_html_table_numbers_follow_display_precision_rules() -> None:
    formatted = positions()[0].model_copy(
        update={
            "quantity": Decimal("6100"),
            "average_cost": Decimal("97.60"),
            "close_price": Decimal("44.45"),
            "daily_value_change": Decimal("37500.40"),
            "market_value": Decimal("622200.40"),
            "unrealized_pnl": Decimal("105970.40"),
        }
    )
    case, _, _, transport = use_case(
        value=snapshot(), position_values=[formatted, positions()[1]]
    )

    case.execute(date(2026, 7, 22))

    html = transport.messages[0].html
    holdings = html.split(">Holdings</h2>", maxsplit=1)[1].split(
        "</table>", maxsplit=1
    )[0]
    contributors = html.split(">Today's Contributors</h2>", maxsplit=1)[1].split(
        "</table>", maxsplit=1
    )[0]
    assert ">6,100</td>" in holdings
    assert ">NT$97.6</td>" in holdings
    assert ">NT$44.45</td>" in holdings
    assert "+NT$105,970</td>" in holdings
    assert "NT$622,200</td>" in holdings
    assert "+NT$37,500</td>" in contributors
    assert ".40</td>" not in holdings


def test_html_summary_emphasizes_daily_profit_loss() -> None:
    case, _, _, transport = use_case(value=snapshot())

    case.execute(date(2026, 7, 22))

    html = transport.messages[0].html
    assert "font-size:20px;font-weight:700;color:#b91c1c" in html
    assert "+NT$10" in html


def test_zero_daily_profit_loss_is_zero_without_positive_sign() -> None:
    unchanged_positions = [
        item.model_copy(update={"daily_value_change": Decimal("0")})
        for item in positions()
    ]
    case, _, _, transport = use_case(
        value=snapshot(), position_values=unchanged_positions
    )

    case.execute(date(2026, 7, 22))

    message = transport.messages[0]
    assert "Amount: NT$0" in message.plain_text
    assert "Percentage: 0.00%" in message.plain_text


def test_multiple_snapshots_create_embedded_png_and_readable_text_history() -> None:
    history = [
        snapshot(date(2026, 7, 20), market_value="1000", net_asset_value="900"),
        snapshot(date(2026, 7, 21), market_value="1100", net_asset_value="1000"),
        snapshot(),
    ]
    case, _, _, transport = use_case(value=snapshot(), history=history)

    case.execute(date(2026, 7, 22))

    message = transport.messages[0]
    assert 'src="cid:pams-asset-change-chart"' in message.html
    assert 'src="cid:pams-stock-net-equity-trend-chart"' in message.html
    assert len(message.inline_images) == 2
    for inline_image in message.inline_images:
        assert inline_image.content.startswith(b"\x89PNG\r\n\x1a\n")
        with Image.open(BytesIO(inline_image.content)) as chart:
            assert chart.format == "PNG"
            assert chart.size == (1200, 650)
    assert "2026-07-20 to 2026-07-22 (3 available snapshots)" in message.plain_text
    assert "2026-07-21 | NT$1,100 | N/A" in message.plain_text
    assert "2026-07-21 | NT$1,000" in message.plain_text


def test_portfolio_trend_chart_uses_market_line_absolute_pnl_bars_and_mondays() -> None:
    assert PORTFOLIO_TREND_SERIES == (
        "Total stock market value",
        "Daily P/L",
    )
    assert _monday_ticks(date(2026, 7, 24), date(2026, 8, 28)) == (
        date(2026, 7, 27),
        date(2026, 8, 3),
        date(2026, 8, 10),
        date(2026, 8, 17),
        date(2026, 8, 24),
    )

    history = [
        snapshot(date(2026, 7, 24)),
        snapshot(date(2026, 7, 27)),
        snapshot(date(2026, 8, 3)),
        snapshot(date(2026, 8, 10)),
        snapshot(date(2026, 8, 17)),
        snapshot(date(2026, 8, 24)),
        snapshot(date(2026, 8, 28)),
    ]
    case, _, _, _ = use_case(value=snapshot())
    report = replace(
        case._build_report(snapshot(), date(2026, 7, 22)),
        history=tuple(
            DailyEmailHistoryPoint(
                snapshot_date=item.snapshot_date,
                total_market_value=item.total_market_value,
                net_asset_value=item.net_asset_value,
            )
            for item in history
        ),
    )
    message = DailyEmailReportRenderer().render(report)
    trend_text = message.plain_text.split("Portfolio Trend\n", 1)[1].split(
        "\n\nToday's Contributors", 1
    )[0]
    assert "Date | Total stock market value | Daily P/L" in trend_text
    assert "Net stock equity" not in trend_text
    assert "Total P/L YTD" not in trend_text
    assert "Realized P/L YTD" not in trend_text
    assert "Unrealized P/L" not in trend_text
    assert "Dividend Income YTD" not in trend_text
    trend_image = message.html.split(
        'alt="10-week total stock market value and daily profit or loss chart"', 1
    )[1].split(">", 1)[0]
    assert 'data-chart-type="mixed-line-bar"' in trend_image
    assert 'data-internal-title="none"' in trend_image
    assert 'data-point-markers="visible"' in trend_image
    assert 'data-primary-axis="Total stock market value"' in trend_image
    assert "Net stock equity" not in trend_image
    assert 'data-secondary-axis="Daily P/L absolute amount"' in trend_image
    assert 'data-secondary-axis-range="nonnegative"' in trend_image
    assert 'data-daily-pnl-baseline="zero"' in trend_image
    assert 'data-daily-pnl-height="absolute"' in trend_image
    assert 'data-daily-pnl-colors="profit:red,loss:green,zero:neutral"' in trend_image
    assert 'data-layer-order="daily-pnl-bars,portfolio-lines"' in trend_image
    assert 'data-series-count="2"' in trend_image
    assert 'data-horizontal-gridlines="visible"' in trend_image
    assert 'data-vertical-gridlines="monday"' in trend_image
    assert 'data-observation-count="7"' in trend_image
    assert 'data-x-axis-ticks="07-27,08-03,08-10,08-17,08-24"' in trend_image


def test_portfolio_trend_uses_exact_ten_calendar_week_window() -> None:
    report_date = date(2026, 10, 14)
    boundary = report_date - timedelta(weeks=10)
    history = [
        snapshot(boundary - timedelta(days=1)),
        snapshot(boundary),
        snapshot(date(2026, 9, 1)),
        snapshot(report_date),
    ]
    case, _, _, _ = use_case(value=snapshot(report_date), history=history)

    report = case._build_report(snapshot(report_date), report_date)

    assert [item.snapshot_date for item in report.history] == [
        boundary,
        date(2026, 9, 1),
        report_date,
    ]


def test_daily_pnl_bars_use_absolute_height_sign_color_and_skip_null() -> None:
    history = (
        DailyEmailHistoryPoint(
            date(2026, 7, 20),
            Decimal("1000"),
            Decimal("900"),
            daily_profit_loss=Decimal("40"),
        ),
        DailyEmailHistoryPoint(
            date(2026, 7, 21),
            Decimal("1100"),
            Decimal("1000"),
            daily_profit_loss=Decimal("-35"),
        ),
        DailyEmailHistoryPoint(
            date(2026, 7, 22),
            Decimal("1200"),
            Decimal("1100"),
            daily_profit_loss=None,
        ),
    )

    assert _daily_pnl_bar_specs(history) == (
        (date(2026, 7, 20), Decimal("40"), DAILY_PNL_PROFIT_BAR),
        (date(2026, 7, 21), Decimal("35"), DAILY_PNL_LOSS_BAR),
    )
    assert history[1].daily_profit_loss == Decimal("-35")


def test_stock_net_equity_trend_preserves_missing_history_without_zero_fill() -> None:
    case, _, _, _ = use_case(value=snapshot())
    report = replace(
        case._build_report(snapshot(), date(2026, 7, 22)),
        history=(
            DailyEmailHistoryPoint(date(2026, 7, 20), Decimal("1000"), Decimal("900")),
            DailyEmailHistoryPoint(date(2026, 7, 21), Decimal("1100"), None),
            DailyEmailHistoryPoint(date(2026, 7, 22), Decimal("1200"), Decimal("1050")),
        ),
        net_equity_history=(
            StockNetEquityHistoryPoint(date(2022, 5, 5), Decimal("900")),
            StockNetEquityHistoryPoint(date(2022, 5, 6), None),
            StockNetEquityHistoryPoint(date(2026, 7, 22), Decimal("1050")),
        ),
    )

    message = DailyEmailReportRenderer().render(report)
    net_equity_image = message.html.split('alt="Stock Net Equity Trend"', 1)[1].split(
        ">", 1
    )[0]

    assert 'data-history-start="2022-05-05"' in net_equity_image
    assert 'data-history-end="2026-07-22"' in net_equity_image
    assert 'data-missing-count="1"' in net_equity_image
    assert 'data-observation-count="2"' in net_equity_image
    assert 'data-series="Stock Net Equity"' in net_equity_image
    assert 'data-series-count="1"' in net_equity_image
    assert "cash" not in net_equity_image.lower()
    assert "invested capital" not in net_equity_image.lower()


def test_sustained_net_equity_breakthrough_requires_three_verified_trading_days() -> (
    None
):
    history = (
        StockNetEquityHistoryPoint(date(2026, 1, 5), Decimal("2600000")),
        StockNetEquityHistoryPoint(date(2026, 1, 6), Decimal("2400000")),
        StockNetEquityHistoryPoint(date(2026, 1, 7), Decimal("2500000")),
        StockNetEquityHistoryPoint(date(2026, 1, 8), Decimal("2600000")),
        StockNetEquityHistoryPoint(date(2026, 1, 9), Decimal("2700000")),
    )

    point = _first_sustained_net_equity_breakthrough(history, Decimal("2500000"))

    assert point is history[2]


def test_sustained_net_equity_breakthrough_skips_closures_but_unknown_breaks() -> None:
    history = (
        StockNetEquityHistoryPoint(date(2026, 1, 9), Decimal("3100000")),
        StockNetEquityHistoryPoint(
            date(2026, 1, 10), None, None, is_expected_market_closure=True
        ),
        StockNetEquityHistoryPoint(
            date(2026, 1, 12), None, StockNetEquityQuality.UNKNOWN
        ),
        StockNetEquityHistoryPoint(date(2026, 1, 13), Decimal("3100000")),
        StockNetEquityHistoryPoint(
            date(2026, 1, 14), Decimal("3100000"), StockNetEquityQuality.VERIFIED
        ),
        StockNetEquityHistoryPoint(
            date(2026, 1, 15), Decimal("3100000"), StockNetEquityQuality.VERIFIED
        ),
    )

    point = _first_sustained_net_equity_breakthrough(history, Decimal("3000000"))

    assert point is history[3]


def test_sustained_net_equity_breakthrough_omits_one_or_two_day_spikes() -> None:
    history = (
        StockNetEquityHistoryPoint(date(2026, 1, 5), Decimal("3100000")),
        StockNetEquityHistoryPoint(date(2026, 1, 6), Decimal("3200000")),
        StockNetEquityHistoryPoint(date(2026, 1, 7), Decimal("2900000")),
    )

    assert _first_sustained_net_equity_breakthrough(history, Decimal("3000000")) is None


def test_stock_net_equity_trend_omits_estimated_series_when_none_exist() -> None:
    case, _, _, _ = use_case(value=snapshot())
    report = replace(
        case._build_report(snapshot(), date(2026, 7, 22)),
        net_equity_history=(
            StockNetEquityHistoryPoint(
                date(2023, 8, 7), Decimal("100"), StockNetEquityQuality.VERIFIED
            ),
            StockNetEquityHistoryPoint(
                date(2023, 9, 8), Decimal("101"), StockNetEquityQuality.VERIFIED
            ),
        ),
    )

    rendered = DailyEmailReportRenderer().render(report)
    chart = rendered.html.split('alt="Stock Net Equity Trend"', 1)[1].split(">", 1)[0]

    assert 'data-series="Stock Net Equity"' in chart
    assert 'data-series-count="1"' in chart
    assert "Verified,Estimated Liability" not in chart


def test_stock_net_equity_weekend_missing_row_does_not_break_line() -> None:
    history = (
        StockNetEquityHistoryPoint(date(2026, 8, 7), Decimal("100")),
        StockNetEquityHistoryPoint(
            date(2026, 8, 8), None, None, is_expected_market_closure=True
        ),
        StockNetEquityHistoryPoint(
            date(2026, 8, 9), None, None, is_expected_market_closure=True
        ),
        StockNetEquityHistoryPoint(date(2026, 8, 10), Decimal("102")),
    )

    segments = _net_equity_chart_segments(history)

    assert [[point.snapshot_date for point in segment] for _, segment in segments] == [
        [date(2026, 8, 7), date(2026, 8, 10)]
    ]


def test_stock_net_equity_confirmed_holiday_missing_row_does_not_break_line() -> None:
    history = (
        StockNetEquityHistoryPoint(date(2026, 2, 27), Decimal("100")),
        StockNetEquityHistoryPoint(
            date(2026, 3, 2), None, None, is_expected_market_closure=True
        ),
        StockNetEquityHistoryPoint(date(2026, 3, 3), Decimal("103")),
    )

    segments = _net_equity_chart_segments(history)

    assert [[point.snapshot_date for point in segment] for _, segment in segments] == [
        [date(2026, 2, 27), date(2026, 3, 3)]
    ]


@pytest.mark.parametrize(
    "gap",
    [
        StockNetEquityHistoryPoint(
            date(2026, 8, 10), None, StockNetEquityQuality.UNKNOWN
        ),
        StockNetEquityHistoryPoint(date(2026, 8, 11), None, None),
    ],
)
def test_stock_net_equity_unknown_or_unexplained_trading_gap_breaks_line(
    gap: StockNetEquityHistoryPoint,
) -> None:
    history = (
        StockNetEquityHistoryPoint(
            gap.snapshot_date.replace(day=gap.snapshot_date.day - 1), Decimal("100")
        ),
        gap,
        StockNetEquityHistoryPoint(
            gap.snapshot_date.replace(day=gap.snapshot_date.day + 1), Decimal("102")
        ),
    )

    segments = _net_equity_chart_segments(history)

    assert len(segments) == 2
    assert all(len(segment) == 1 for _, segment in segments)


def test_qualified_production_snapshot_has_priority_but_unknown_is_preserved() -> None:
    imported = [
        HistoricalStockNetEquity(
            snapshot_date=date(2026, 7, 21),
            total_market_value=Decimal("1000"),
            pledge_debt=Decimal("0"),
            margin_debt=Decimal("0"),
            total_liabilities=Decimal("0"),
            stock_net_equity=Decimal("800"),
            quality_status=StockNetEquityQuality.ESTIMATED_LIABILITY,
            source="fixture",
            source_reference="fixture:estimated",
        ),
        HistoricalStockNetEquity(
            snapshot_date=date(2026, 7, 22),
            stock_net_equity=Decimal("999"),
            quality_status=StockNetEquityQuality.UNKNOWN,
            source="fixture",
            source_reference="fixture:mismatch",
        ),
    ]
    history = [
        snapshot(date(2026, 7, 21), net_asset_value="900"),
        snapshot(date(2026, 7, 22), net_asset_value="1100"),
    ]
    case, _, _, _ = use_case(value=history[-1], history=history, stock_history=imported)

    report = case._build_report(history[-1], date(2026, 7, 22))
    by_date = {item.snapshot_date: item for item in report.net_equity_history}

    assert by_date[date(2026, 7, 21)].net_asset_value == Decimal("900")
    assert by_date[date(2026, 7, 21)].quality_status is StockNetEquityQuality.VERIFIED
    assert by_date[date(2026, 7, 22)].quality_status is StockNetEquityQuality.UNKNOWN


def test_stock_net_equity_history_uses_fixed_cross_year_range_and_report_end() -> None:
    report_date = date(2026, 7, 22)
    history = [
        snapshot(date(2023, 12, 29), net_asset_value="800"),
        snapshot(date(2025, 1, 2), net_asset_value="900"),
        snapshot(report_date, net_asset_value="1100"),
    ]
    case, _, _, _ = use_case(value=history[-1], history=history)

    report = case._build_report(history[-1], report_date)
    available = {
        item.snapshot_date: item.net_asset_value
        for item in report.net_equity_history
        if item.net_asset_value is not None
    }

    assert report.net_equity_history[0].snapshot_date == STOCK_NET_EQUITY_HISTORY_START
    assert report.net_equity_history[-1].snapshot_date == report_date
    missing = next(
        item
        for item in report.net_equity_history
        if item.snapshot_date == date(2023, 12, 30)
    )
    assert missing.net_asset_value is None
    assert missing.quality_status is None
    assert missing.is_expected_market_closure is True
    assert available == {
        date(2023, 12, 29): Decimal("800"),
        date(2025, 1, 2): Decimal("900"),
        report_date: Decimal("1100"),
    }
    ticks = _monthly_ticks(STOCK_NET_EQUITY_HISTORY_START, report_date)
    assert ticks[0] == (date(2023, 8, 7), "2023-08")
    assert ticks[1] == (date(2023, 9, 1), "09")
    assert ticks[-1] == (date(2026, 7, 1), "07")
    assert len(ticks) == 36


def test_stock_net_equity_milestone_uses_exact_first_threshold_hit() -> None:
    history = (
        StockNetEquityHistoryPoint(date(2024, 1, 1), Decimal("999999")),
        StockNetEquityHistoryPoint(date(2024, 1, 2), Decimal("1000000")),
        StockNetEquityHistoryPoint(date(2024, 1, 3), Decimal("1200000")),
    )

    milestones = _net_equity_milestones(history)
    by_threshold = dict(milestones)

    assert by_threshold[Decimal("1000000")].snapshot_date == date(2024, 1, 2)


def test_stock_net_equity_milestone_uses_first_value_above_threshold() -> None:
    history = (
        StockNetEquityHistoryPoint(date(2024, 1, 1), Decimal("900000")),
        StockNetEquityHistoryPoint(date(2024, 1, 2), Decimal("1100000")),
    )

    milestones = _net_equity_milestones(history)
    by_threshold = dict(milestones)

    assert by_threshold[Decimal("1000000")].snapshot_date == date(2024, 1, 2)


def test_stock_net_equity_milestones_are_first_reached_for_non_monotonic_history() -> (
    None
):
    history = (
        StockNetEquityHistoryPoint(date(2024, 1, 4), Decimal("1300000")),
        StockNetEquityHistoryPoint(date(2024, 1, 1), Decimal("900000")),
        StockNetEquityHistoryPoint(date(2024, 1, 2), Decimal("1100000")),
        StockNetEquityHistoryPoint(date(2024, 1, 3), Decimal("800000")),
    )

    milestones = _net_equity_milestones(history)

    assert [(threshold, point.snapshot_date) for threshold, point in milestones] == [
        (Decimal("500000"), date(2024, 1, 1)),
        (Decimal("1000000"), date(2024, 1, 2)),
    ]
    assert all(threshold != Decimal("1500000") for threshold, _ in milestones)


def test_stock_net_equity_milestones_extend_dynamically_every_half_million() -> None:
    history = (
        StockNetEquityHistoryPoint(date(2026, 1, 2), Decimal("490000")),
        StockNetEquityHistoryPoint(date(2026, 1, 5), Decimal("1750000")),
        StockNetEquityHistoryPoint(date(2026, 1, 6), Decimal("2400000")),
        StockNetEquityHistoryPoint(date(2026, 1, 7), Decimal("3600000")),
    )

    milestones = _net_equity_milestones(history)

    assert [threshold for threshold, _ in milestones] == [
        Decimal("500000"),
        Decimal("1000000"),
        Decimal("1500000"),
        Decimal("2000000"),
        Decimal("3500000"),
    ]
    assert dict(milestones)[Decimal("3500000")].snapshot_date == date(2026, 1, 7)
    assert Decimal("4000000") not in dict(milestones)


def test_stock_net_equity_y_axis_uses_fixed_half_million_ticks() -> None:
    ticks = _net_equity_y_axis_ticks(
        (Decimal("1005340"), Decimal("3000000"), Decimal("3000001"))
    )

    assert ticks == tuple(Decimal("500000") * step for step in range(11))
    assert all(
        later - earlier == Decimal("500000")
        for earlier, later in zip(ticks, ticks[1:], strict=False)
    )


def test_stock_net_equity_chart_metadata_exposes_monthly_ticks_and_milestones() -> None:
    case, _, _, _ = use_case(value=snapshot())
    report = replace(
        case._build_report(snapshot(), date(2026, 7, 22)),
        net_equity_history=(
            StockNetEquityHistoryPoint(date(2026, 5, 1), Decimal("900000")),
            StockNetEquityHistoryPoint(date(2026, 6, 2), Decimal("1500001")),
            StockNetEquityHistoryPoint(date(2026, 7, 22), Decimal("1600000")),
        ),
    )

    rendered = DailyEmailReportRenderer().render(report)
    chart = rendered.html.split('alt="Stock Net Equity Trend"', 1)[1].split(">", 1)[0]

    assert 'data-y-tick-interval="500000"' in chart
    assert 'data-x-axis-interval="monthly"' in chart
    assert 'data-x-axis-ticks="2026-05,06,07,08,09,10,11,12"' in chart
    assert (
        'data-milestones="500000:2026-05-01,1000000:2026-06-02,'
        '1500000:2026-06-02"' in chart
    )


def test_stock_net_equity_trend_is_the_final_email_section() -> None:
    history = [snapshot(date(2026, 7, 21)), snapshot()]
    case, _, _, _ = use_case(value=snapshot(), history=history)

    rendered = DailyEmailReportRenderer().render(
        case._build_report(snapshot(), date(2026, 7, 22))
    )

    heading = '<h2 style="font-size:18px;margin-top:24px">Stock Net Equity Trend</h2>'
    assert rendered.html.rfind("<h2") == rendered.html.index(heading)
    assert rendered.plain_text.rstrip().endswith("2026-07-22 | NT$1,100 | VERIFIED")


def test_portfolio_trend_uses_persisted_position_daily_pnl_and_preserves_null() -> None:
    dates = (date(2026, 7, 20), date(2026, 7, 21), date(2026, 7, 22))
    history = [
        snapshot(dates[0], market_value="1000", net_asset_value="900"),
        snapshot(dates[1], market_value="1100", net_asset_value="1000"),
        snapshot(dates[2], market_value="1200", net_asset_value="1100"),
    ]
    historical_positions = [
        positions()[0].model_copy(
            update={
                "snapshot_date": dates[0],
                "daily_value_change": Decimal("25"),
                "daily_return": Decimal("0.025"),
            }
        ),
        positions()[1].model_copy(
            update={
                "snapshot_date": dates[0],
                "daily_value_change": Decimal("15"),
                "daily_return": Decimal("0.075"),
            }
        ),
        positions()[0].model_copy(
            update={
                "snapshot_date": dates[1],
                "daily_value_change": Decimal("-30"),
                "daily_return": Decimal("-0.03"),
            }
        ),
        positions()[1].model_copy(
            update={
                "snapshot_date": dates[1],
                "daily_value_change": Decimal("-5"),
                "daily_return": Decimal("-0.025"),
            }
        ),
        positions()[0].model_copy(
            update={
                "snapshot_date": dates[2],
                "daily_value_change": Decimal("0"),
                "daily_return": None,
            }
        ),
        positions()[1].model_copy(
            update={
                "snapshot_date": dates[2],
                "daily_value_change": Decimal("0"),
                "daily_return": Decimal("0"),
            }
        ),
    ]
    case, _, _, _ = use_case(
        value=history[-1], history=history, position_values=historical_positions
    )

    report = case._build_report(history[-1], dates[-1])
    message = DailyEmailReportRenderer().render(report)

    assert [item.total_market_value for item in report.history] == [
        Decimal("1000"),
        Decimal("1100"),
        Decimal("1200"),
    ]
    assert [item.net_asset_value for item in report.history] == [
        Decimal("900"),
        Decimal("1000"),
        Decimal("1100"),
    ]
    assert [item.daily_profit_loss for item in report.history] == [
        Decimal("40"),
        Decimal("-35"),
        None,
    ]
    assert 'data-daily-pnl-values="40,-35,null"' in message.html
    assert "2026-07-20 | NT$1,000 | +NT$40" in message.plain_text
    assert "2026-07-21 | NT$1,100 | -NT$35" in message.plain_text
    assert "2026-07-22 | NT$1,200 | N/A" in message.plain_text
    assert "2026-07-20 | NT$900" in message.plain_text
    assert "2026-07-21 | NT$1,000" in message.plain_text
    assert "2026-07-22 | NT$1,100" in message.plain_text


def test_resend_asset_flow_publishes_png_and_uses_https_without_attachment() -> None:
    history = [
        snapshot(date(2026, 7, 21), market_value="1100", net_asset_value="1000"),
        snapshot(),
    ]
    store = AssetStoreStub()
    case, _, _, transport = use_case(
        value=snapshot(), history=history, asset_store=store
    )

    case.execute(date(2026, 7, 22))

    assert len(store.calls) == 2
    assert all(call[0].startswith(b"\x89PNG\r\n\x1a\n") for call in store.calls)
    assert all(call[1] == "image/png" for call in store.calls)
    assert [call[2] for call in store.calls] == [
        "daily-report/2026-07-22/asset-change.png",
        "daily-report/2026-07-22/pams-stock-net-equity-trend.png",
    ]
    message = transport.messages[0]
    assert f'src="{store.url}"' in message.html
    assert "cid:" not in message.html
    assert message.inline_images == ()
    assert "2026-07-21 | NT$1,100 | N/A" in message.plain_text
    assert "2026-07-21 | NT$1,000" in message.plain_text


def test_forced_resend_preserves_prior_delivery_and_asset_paths() -> None:
    history = [snapshot(date(2026, 7, 21)), snapshot()]
    store = AssetStoreStub()
    delivery = DeliveryStub()
    delivery.status = "SENT"
    case, _, _, transport = use_case(
        value=snapshot(),
        history=history,
        delivery=delivery,
        asset_store=store,
    )

    case.execute(date(2026, 7, 22), force=True)
    case.execute(date(2026, 7, 22), force=True)

    paths = [call[2] for call in store.calls]
    assert len(paths) == len(set(paths)) == 4
    assert all(path.startswith("daily-report/2026-07-22/manual-") for path in paths)
    assert len(transport.messages) == 2
    assert delivery.status == "SENT"
    assert list(delivery.manual.values()) == ["SENT", "SENT"]
    assert all(message.subject.endswith("（更新版）") for message in transport.messages)


def test_asset_upload_failure_marks_retryable_and_prevents_email() -> None:
    history = [snapshot(date(2026, 7, 21)), snapshot()]
    delivery = DeliveryStub()
    store = AssetStoreStub(error=RuntimeError("storage unavailable"))
    case, _, _, transport = use_case(
        value=snapshot(),
        history=history,
        delivery=delivery,
        asset_store=store,
    )

    with pytest.raises(
        DailyReportDeliveryError,
        match="daily report delivery failed: RuntimeError: storage unavailable",
    ):
        case.execute(date(2026, 7, 22))

    assert transport.messages == []
    assert delivery.status == "FAILED"


def test_one_snapshot_resend_fallback_does_not_publish_asset() -> None:
    store = AssetStoreStub()
    case, _, _, transport = use_case(value=snapshot(), asset_store=store)

    case.execute(date(2026, 7, 22))

    assert store.calls == []
    assert transport.messages[0].inline_images == ()
    assert "a trend chart requires at least two snapshots" in transport.messages[0].html


def test_available_snapshots_in_ten_week_window_render_without_padding() -> None:
    history = [
        snapshot(date(2026, 7, 21), market_value="1100", net_asset_value="1000"),
        snapshot(),
    ]
    case, _, _, transport = use_case(value=snapshot(), history=history)

    case.execute(date(2026, 7, 22))

    assert "(2 available snapshots)" in transport.messages[0].plain_text
    assert len(transport.messages[0].inline_images) == 2


def test_history_preserves_all_snapshots_within_ten_week_window() -> None:
    history = [
        snapshot(
            date(2026, 6, 18 + index),
            market_value=str(900 + index),
            net_asset_value=str(800 + index),
        )
        for index in range(1, 13)
    ]
    history.extend(
        snapshot(
            date(2026, 7, index),
            market_value=str(1000 + index),
            net_asset_value=str(900 + index),
        )
        for index in range(1, 23)
    )
    case, _, _, transport = use_case(value=snapshot(), history=history)

    case.execute(date(2026, 7, 22))

    text = transport.messages[0].plain_text
    portfolio_trend_text = text.split("Portfolio Trend\n", 1)[1].split(
        "\n\nToday's Contributors", 1
    )[0]
    assert "(34 available snapshots)" in portfolio_trend_text
    assert "2026-06-19 |" in portfolio_trend_text
    assert "2026-07-22 |" in portfolio_trend_text


def test_one_snapshot_uses_clear_chart_fallback_without_attachment() -> None:
    case, _, _, transport = use_case(value=snapshot())

    case.execute(date(2026, 7, 22))

    message = transport.messages[0]
    fallback = (
        "Only one portfolio snapshot is available; "
        "a trend chart requires at least two snapshots."
    )
    assert fallback in message.plain_text
    assert fallback in message.html
    assert message.inline_images == ()


def test_repeated_delivery_is_a_successful_no_op() -> None:
    delivery = DeliveryStub()
    assets = AssetStoreStub()
    case, _, _, transport = use_case(
        value=snapshot(), delivery=delivery, asset_store=assets
    )
    assert case.execute(date(2026, 7, 22)).status == "sent"
    first_asset_count = len(assets.calls)

    assert case.execute(date(2026, 7, 22)).status == "already_sent"
    assert len(transport.messages) == 1
    assert len(assets.calls) == first_asset_count


def test_double_claim_allows_only_one_sender() -> None:
    delivery = DeliveryStub()
    first, _, _, first_transport = use_case(value=snapshot(), delivery=delivery)
    second, _, _, second_transport = use_case(value=snapshot(), delivery=delivery)

    assert first.execute(date(2026, 7, 22)).status == "sent"
    assert second.execute(date(2026, 7, 22)).status == "already_sent"
    assert len(first_transport.messages) == 1
    assert second_transport.messages == []


def test_other_report_date_can_be_delivered() -> None:
    delivery = DeliveryStub()
    first, _, _, _ = use_case(value=snapshot(), delivery=delivery)
    assert first.execute(date(2026, 7, 22)).status == "sent"

    delivery.status = None
    next_date = date(2026, 7, 23)
    second, _, _, transport = use_case(
        value=snapshot(next_date),
        delivery=delivery,
        position_values=[
            item.model_copy(update={"snapshot_date": next_date}) for item in positions()
        ],
    )
    assert second.execute(next_date).status == "sent"
    assert len(transport.messages) == 1


def test_incomplete_position_coverage_fails_before_asset_or_email() -> None:
    assets = AssetStoreStub()
    case, _, _, transport = use_case(
        value=snapshot(),
        position_values=[positions()[0]],
        asset_store=assets,
    )

    with pytest.raises(DailyReportValuationIncompleteError, match="8299"):
        case.execute(date(2026, 7, 22))

    assert assets.calls == []
    assert transport.messages == []


def test_force_resends_a_sent_report() -> None:
    delivery = DeliveryStub()
    delivery.status = "SENT"
    case, update, _, transport = use_case(value=snapshot(), delivery=delivery)
    assert case.execute(date(2026, 7, 22), force=True).status == "sent"
    assert update.calls == [(date(2026, 7, 22), False, True)]
    assert len(transport.messages) == 1


def test_automatic_force_rebuilds_before_delivery() -> None:
    case, update, _, transport = use_case(value=snapshot())

    assert case.execute(force=True).status == "sent"
    assert update.calls == [(None, False, True)]
    assert len(transport.messages) == 1


def test_failure_is_retryable_and_success_replaces_failed_state() -> None:
    delivery = DeliveryStub()
    failing = TransportStub(RuntimeError("SMTP unavailable"))
    case, _, _, _ = use_case(value=snapshot(), delivery=delivery, transport=failing)
    with pytest.raises(
        DailyReportDeliveryError,
        match="daily report delivery failed: RuntimeError: SMTP unavailable",
    ) as raised:
        case.execute(date(2026, 7, 22))
    assert isinstance(raised.value.__cause__, RuntimeError)
    assert delivery.status == "FAILED"
    assert delivery.error == "RuntimeError"

    successful = TransportStub()
    retry, _, _, _ = use_case(value=snapshot(), delivery=delivery, transport=successful)
    assert retry.execute(date(2026, 7, 22)).status == "sent"
    assert delivery.status == "SENT"


def test_dry_run_does_not_send_or_mark_sent() -> None:
    case, _, delivery, transport = use_case(value=snapshot())
    result = case.execute(date(2026, 7, 22), dry_run=True)
    assert result.status == "dry_run"
    assert result.subject == "PAMS Daily Portfolio Report - 2026-07-22"
    assert transport.messages == []
    assert delivery.status is None


def test_explicit_missing_snapshot_does_not_fall_back() -> None:
    case, update, _, transport = use_case(value=None)
    with pytest.raises(DailyReportSnapshotMissingError):
        case.execute(date(2026, 7, 21))
    assert update.calls == []
    assert transport.messages == []


def test_automatic_mode_updates_then_uses_latest_persisted_snapshot() -> None:
    case, update, _, transport = use_case(value=snapshot())
    result = case.execute()
    assert update.calls == [(None, False, False)]
    assert result.report_date == date(2026, 7, 23)
    assert len(transport.messages) == 1


def test_smtp_transport_uses_starttls_and_multipart_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            calls.append((host, port, timeout))

        def __enter__(self) -> "FakeSMTP":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def ehlo(self) -> None:
            calls.append("ehlo")

        def starttls(self, *, context: object) -> None:
            calls.append(("starttls", context is not None))

        def login(self, username: str, password: str) -> None:
            calls.append(("login", username, password))

        def send_message(self, message: object) -> None:
            calls.append(message)

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    SMTPEmailTransport("smtp.example.com", 587, "user", "secret").send(
        EmailEnvelope(
            "from@example.com",
            "to@example.com",
            "subject",
            "plain",
            '<p>html<img src="cid:chart"></p>',
            (InlineImage("chart", "chart.png", "image/png", b"png-content"),),
        )
    )
    assert ("starttls", True) in calls
    assert ("login", "user", "secret") in calls
    message = calls[-1]
    assert message.is_multipart()
    attachment = next(
        part for part in message.walk() if part.get_content_type() == "image/png"
    )
    assert attachment["Content-ID"] == "<chart>"
    assert attachment.get_content_disposition() == "inline"
    assert attachment.get_filename() is None
    assert attachment.get_payload(decode=True) == b"png-content"


def test_manual_delivery_failure_preserves_original_sent() -> None:
    delivery = DeliveryStub()
    delivery.status = "SENT"
    case, _, _, _ = use_case(
        value=snapshot(),
        delivery=delivery,
        transport=TransportStub(RuntimeError("failure")),
    )
    with pytest.raises(DailyReportDeliveryError):
        case.execute(date(2026, 7, 22), force=True)
    assert delivery.status == "SENT"
    assert list(delivery.manual.values()) == ["FAILED"]


def test_manual_closed_day_keeps_verified_market_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    market_day = date(2026, 7, 22)
    report_day = date(2026, 7, 25)
    case, update, _, transport = use_case(value=snapshot(market_day))
    monkeypatch.setattr(
        update,
        "execute",
        lambda *args, **kwargs: SimpleNamespace(
            mode=UpdateMode.ACCOUNTING_UPDATED, verified_source_date=None
        ),
    )
    assert case.execute(report_day, force=True).report_date == report_day
    assert "Report date: 2026-07-25" in transport.messages[0].plain_text
    assert "Verified market source date: 2026-07-22" in transport.messages[0].plain_text


def test_real_delivery_repository_keeps_original_and_all_manual_attempts(
    connection: sqlite3.Connection,
) -> None:
    initialize_schema(connection)
    repository = SQLiteReportDeliveryRepository(connection)
    case, _, _, transport = use_case(value=snapshot())
    case._deliveries = repository
    day = date(2026, 7, 22)
    assert case.execute(day).status == "sent"
    original = tuple(connection.execute("SELECT * FROM report_deliveries").fetchone())
    assert case.execute(day, force=True).status == "sent"
    transport.error = RuntimeError("synthetic private token")
    with pytest.raises(DailyReportDeliveryError):
        case.execute(day, force=True)
    assert case.execute(day).status == "already_sent"
    assert (
        tuple(
            connection.execute(
                "SELECT * FROM report_deliveries WHERE report_type='daily_portfolio'"
            ).fetchone()
        )
        == original
    )
    assert [
        tuple(row)
        for row in connection.execute(
            "SELECT status,error_message FROM report_deliveries WHERE report_type LIKE '%:manual:%' ORDER BY status"
        )
    ] == [("FAILED", "RuntimeError"), ("SENT", None)]


def test_calendar_uses_report_year_when_year_end_valuation_is_reused() -> None:
    valuation = snapshot(date(2026, 12, 31))
    accounting_date = date(2027, 1, 1)
    case, _, _, _ = use_case(value=valuation)

    def build_sections(
        valuation_date: date, *args: object, dividend_as_of: date, **kwargs: object
    ) -> DailyReportSections:
        assert valuation_date == valuation.snapshot_date
        assert dividend_as_of == accounting_date
        return DailyReportSections()

    case._section_builder = SimpleNamespace(execute=build_sections)
    case._build_report(valuation, valuation.snapshot_date, accounting_date)


@pytest.mark.parametrize("mail_fails", [True, False])
def test_failure_notice_claim_is_separate_and_never_retried(mail_fails: bool) -> None:
    class FailingUpdate:
        def execute(self, *_args: object, **_kwargs: object) -> object:
            raise _temporary_calendar_failure(twse_date=date(2026, 7, 23))

    class Mail:
        def __init__(self) -> None:
            self.messages: list[EmailEnvelope] = []

        def send(self, envelope: EmailEnvelope) -> None:
            self.messages.append(envelope)
            if mail_fails:
                raise TimeoutError("ambiguous delivery")

    with sqlite3.connect(":memory:") as connection:
        initialize_schema(connection)
        transport = Mail()
        case = SendDailyReportUseCase(
            FailingUpdate(),
            SnapshotStub(None),
            PositionStub(),
            HoldingStub(),
            SQLiteReportDeliveryRepository(connection),
            DailyEmailReportRenderer(),
            transport,
            "sender@example.com",
            "recipient@example.com",
            today=lambda: date(2026, 7, 23),
            notify_failures=True,
        )
        for dry_run in (True, False, False):
            with pytest.raises(DailyReportSnapshotMissingError):
                case.execute(dry_run=dry_run)
        assert len(transport.messages) == 1
        assert transport.messages[0].subject == "PAMS Daily Report failed - 2026-07-23"
        assert connection.execute(
            "SELECT report_type, status FROM report_deliveries"
        ).fetchall() == [
            ("daily_portfolio:failure-notice", "SENDING" if mail_fails else "SENT")
        ]
        assert (
            connection.execute("SELECT count(*) FROM daily_snapshots").fetchone()[0]
            == 0
        )
        assert (
            connection.execute("SELECT count(*) FROM position_snapshots").fetchone()[0]
            == 0
        )
