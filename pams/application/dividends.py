"""Application workflows for official normalized dividend events."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256

from domain import DividendEvent, Market
from market_data import ProviderDataError
from market_data.dividend_payments import (
    OfficialDividendPaymentProvider,
    RawDividendPayment,
)
from market_data.dividends import OfficialDividendProvider, RawDividendEvent
from repositories import (
    DividendEventRepository,
    HoldingRepository,
    TransactionRepository,
)
from services.dividend_events import (
    FIELDS,
    compatible,
    merge_distribution,
    reconcile_distributions,
)


class DividendEventError(ValueError):
    """A dividend command cannot complete with valid official data."""


@dataclass(frozen=True)
class DividendUpdateResult:
    fetched: int
    upserted: int
    payment_dates_enriched: int = 0
    payment_enrichment_available: bool = True


LOGGER = logging.getLogger(__name__)

_UNAVAILABLE_DIVIDEND_AMOUNTS = frozenset(
    {"", "-", "--", "N/A", "None", "尚未公告", "尚未確定"}
)


def _roc_date(value: str) -> date:
    cleaned = (
        value.strip()
        .replace("/", "")
        .replace("年", "")
        .replace("月", "")
        .replace("日", "")
    )
    if not 5 <= len(cleaned) <= 7 or not cleaned.isdigit():
        raise ProviderDataError(f"Malformed official dividend date: {value!r}")
    try:
        return date(int(cleaned[:-4]) + 1911, int(cleaned[-4:-2]), int(cleaned[-2:]))
    except ValueError as error:
        raise ProviderDataError(
            f"Malformed official dividend date: {value!r}"
        ) from error


def _optional_decimal(value: str) -> Decimal | None:
    cleaned = value.strip().replace(",", "")
    if cleaned in _UNAVAILABLE_DIVIDEND_AMOUNTS:
        return None
    try:
        result = Decimal(cleaned)
    except InvalidOperation as error:
        raise ProviderDataError(
            f"Malformed official dividend amount: {value!r}"
        ) from error
    if not result.is_finite() or result < 0:
        raise ProviderDataError(f"Malformed official dividend amount: {value!r}")
    return result


class NormalizeDividendEventsUseCase:
    """Validate raw official rows and assign deterministic distribution keys."""

    def execute(self, rows: tuple[RawDividendEvent, ...]) -> tuple[DividendEvent, ...]:
        normalized: dict[str, DividendEvent] = {}
        fetched_at = datetime.now(UTC)
        for row in rows:
            symbol = row.symbol.strip().upper()
            if not symbol or not row.name.strip():
                LOGGER.warning("Skipping dividend row with missing identity")
                continue
            try:
                ex_date = _roc_date(row.ex_dividend_date)
            except ProviderDataError:
                LOGGER.warning("Skipping dividend row with invalid ex-date")
                continue
            record = self._field(_roc_date, row.record_date)
            payment = self._field(_roc_date, row.payment_date)
            if payment is not None and payment < ex_date:
                payment = None
            cash = (
                None
                if row.cash_is_estimate
                else self._field(_optional_decimal, row.cash_dividend_per_share)
            )
            stock = self._field(_optional_decimal, row.stock_dividend_per_share)
            identity = (
                f"{row.market.value}|{symbol}|{ex_date}|{row.source}|{record}|{payment}"
            )
            event_id = sha256(identity.encode()).hexdigest()
            event = DividendEvent(
                source_event_id=event_id,
                symbol=symbol,
                market=row.market,
                name=row.name.strip(),
                dividend_year=ex_date.year,
                ex_dividend_date=ex_date,
                record_date=record,
                payment_date=payment,
                cash_dividend_per_share=cash,
                stock_dividend_per_share=stock,
                source=row.source,
                source_updated_at=row.source_updated_at,
                fetched_at=fetched_at,
            )
            known = normalized.get(event_id)
            if known is not None and not compatible(known, event):
                details = tuple(getattr(event, field) for field in FIELDS)
                event_id = sha256(f"{identity}|{details}".encode()).hexdigest()
                event = event.model_copy(update={"source_event_id": event_id})
                known = normalized.get(event_id)
            normalized[event_id] = merge_distribution(known, event) if known else event
        return tuple(reconcile_distributions(normalized.values()))

    @staticmethod
    def _field[T](parse: Callable[[str], T], value: str) -> T | None:
        if value.strip() in _UNAVAILABLE_DIVIDEND_AMOUNTS:
            return None
        try:
            return parse(value)
        except ProviderDataError:
            LOGGER.warning("Ignoring invalid dividend field")
            return None


class DividendEventUseCase:
    """Fetch, persist, and inspect current-portfolio official events."""

    def __init__(
        self,
        provider: OfficialDividendProvider,
        repository: DividendEventRepository,
        holdings: HoldingRepository,
        payment_provider: OfficialDividendPaymentProvider | None = None,
        transactions: TransactionRepository | None = None,
    ) -> None:
        self.provider = provider
        self.repository = repository
        self.holdings = holdings
        self.payment_provider = payment_provider
        self.transactions = transactions
        self.normalizer = NormalizeDividendEventsUseCase()

    def update(
        self,
        *,
        market: Market | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> DividendUpdateResult:
        if start_date is not None and end_date is not None and start_date > end_date:
            raise DividendEventError("Dividend date range start must not exceed end")
        raw = self.provider.fetch(market, start_date, end_date)
        active = {
            (item.symbol, item.market)
            for item in self.holdings.list_all()
            if item.quantity > 0
        }
        if self.transactions is not None:
            active.update(
                (item.symbol, item.market)
                for item in self.transactions.list_all()
                if end_date is None or item.trade_date <= end_date
            )
        events = [
            item
            for item in self.normalizer.execute(raw)
            if (item.symbol, item.market) in active
            and (start_date is None or item.ex_dividend_date >= start_date)
            and (end_date is None or item.ex_dividend_date <= end_date)
        ]
        existing = self.repository.list_filtered(
            start_date=start_date, end_date=end_date
        )
        enriched = 0
        payment_available = True
        if self.payment_provider is not None and events:
            period_start = start_date or date(
                min(item.dividend_year for item in events), 1, 1
            )
            period_end = end_date or date(
                max(item.dividend_year for item in events), 12, 31
            )
            symbols_by_market = {
                value: tuple(
                    sorted(
                        symbol
                        for symbol, market_value in active
                        if market_value is value
                    )
                )
                for value in Market
            }
            try:
                payments = self.payment_provider.fetch(
                    symbols_by_market, period_start, period_end
                )
                events, enriched = self._enrich_payment_dates(events, payments)
            except Exception as error:
                payment_available = False
                LOGGER.warning(
                    "official dividend payment-date enrichment unavailable",
                    extra={
                        "provider": "MOPS t108sb27",
                        "error_type": type(error).__name__,
                    },
                )
        pending = {}
        for event in events:
            matches = [
                known
                for known in (*existing, *pending.values())
                if compatible(known, event)
            ]
            unique = {item.source_event_id: item for item in matches}
            if len(unique) == 1:
                event = merge_distribution(next(iter(unique.values())), event)
            elif len(unique) > 1 and len(reconcile_distributions(unique.values())) == 1:
                canonical = max(
                    unique.values(),
                    key=lambda item: (
                        sum(getattr(item, field) is not None for field in FIELDS),
                        item.source_event_id,
                    ),
                )
                event = merge_distribution(canonical, event)
            elif event.source_event_id in unique:
                event = merge_distribution(unique[event.source_event_id], event)
            elif any(
                item.source_event_id == event.source_event_id for item in existing
            ):
                details = tuple(getattr(event, field) for field in FIELDS)
                event = event.model_copy(
                    update={
                        "source_event_id": sha256(
                            f"{event.source_event_id}|{details}".encode()
                        ).hexdigest(),
                    }
                )
            pending[event.source_event_id] = event
        written = self.repository.upsert_many(list(pending.values()))
        return DividendUpdateResult(len(raw), written, enriched, payment_available)

    @staticmethod
    def _enrich_payment_dates(
        events: list[DividendEvent], payments: tuple[RawDividendPayment, ...]
    ) -> tuple[list[DividendEvent], int]:
        by_key: dict[tuple[Market, str, date], list[int]] = {}
        for index, event in enumerate(events):
            key = (event.market, event.symbol, event.ex_dividend_date)
            by_key.setdefault(key, []).append(index)
        values = list(events)
        enriched = 0
        candidates: dict[int, set[tuple[date, str]]] = {}
        for payment in payments:
            symbol = payment.symbol.strip().upper()
            try:
                ex_date = _roc_date(payment.ex_dividend_date)
                payment_date = _roc_date(payment.payment_date)
            except ProviderDataError:
                LOGGER.warning("Skipping dividend payment row with invalid date")
                continue
            if payment_date < ex_date:
                continue
            matches = by_key.get((payment.market, symbol, ex_date), [])
            if len(matches) == 1:
                candidates.setdefault(matches[0], set()).add(
                    (payment_date, payment.source)
                )
        for index, observations in candidates.items():
            dates = {day for day, _ in observations}
            if len(dates) != 1:
                LOGGER.warning("Conflicting official dividend payment dates")
                continue
            (payment_date,) = dates
            if values[index].payment_date is not None:
                if values[index].payment_date != payment_date:
                    LOGGER.warning("Conflicting official dividend payment dates")
                continue
            sources = set(values[index].source.split(" + "))
            sources.update(source for _, source in observations)
            values[index] = values[index].model_copy(
                update={
                    "payment_date": payment_date,
                    "source": " + ".join(sorted(sources)),
                }
            )
            enriched += 1
        return values, enriched

    def list(
        self,
        *,
        market: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[DividendEvent, ...]:
        if start_date is not None and end_date is not None and start_date > end_date:
            raise DividendEventError("Dividend date range start must not exceed end")
        return tuple(
            self.repository.list_filtered(
                market=market, start_date=start_date, end_date=end_date
            )
        )

    def show(
        self, symbol: str, *, year: int | None = None
    ) -> tuple[DividendEvent, ...]:
        values = self.repository.list_filtered(symbol=symbol.strip().upper(), year=year)
        if not values:
            raise DividendEventError(
                f"No persisted dividend events for {symbol.strip().upper()}"
            )
        return tuple(values)
