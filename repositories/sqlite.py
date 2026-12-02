"""SQLite implementations of the PAMS repository contracts."""

import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

from domain import (
    AnnualPnlSnapshot,
    BrokerImportRecord,
    CorporateAction,
    Currency,
    DailySnapshot,
    Dividend,
    DividendEvent,
    FxRate,
    HistoricalStockNetEquity,
    Holding,
    InvestmentCostEvent,
    Liability,
    LiabilityPrincipalEvent,
    LotAllocation,
    MarginFinancingPosition,
    Market,
    PositionSnapshot,
    PriceQuote,
    Transaction,
    TransactionCostPoolOpening,
    WatchlistItem,
)


def _utc_datetime(value: object) -> datetime:
    """Normalize database timestamps before domain validation."""
    parsed = (
        value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    )
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


class SQLiteTransactionCostPoolOpeningRepository:
    """Read audited legacy cash/margin cost-pool openings."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_all(self) -> list[TransactionCostPoolOpening]:
        rows = self.connection.execute(
            """SELECT * FROM transaction_cost_pool_openings
            ORDER BY effective_date, market, symbol"""
        ).fetchall()
        return [
            TransactionCostPoolOpening(
                symbol=row["symbol"],
                market=Market(row["market"]),
                currency=Currency(row["currency"]),
                effective_date=date.fromisoformat(row["effective_date"]),
                cash_quantity=_decimal(row["cash_quantity"]),
                margin_quantity=_decimal(row["margin_quantity"]),
                source=row["source"],
                source_reference=row["source_reference"],
            )
            for row in rows
        ]

    def delete(self, opening: TransactionCostPoolOpening) -> None:
        """Delete one exact audited opening as part of a controlled restatement."""
        cursor = self.connection.execute(
            """DELETE FROM transaction_cost_pool_openings
            WHERE symbol = ? AND market = ? AND currency = ? AND effective_date = ?
            AND cash_quantity = ? AND margin_quantity = ? AND source = ?
            AND source_reference = ?""",
            (
                opening.symbol,
                opening.market.value,
                opening.currency.value,
                opening.effective_date.isoformat(),
                str(opening.cash_quantity),
                str(opening.margin_quantity),
                opening.source,
                opening.source_reference,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("transaction cost-pool opening precondition failed")
        if self.auto_commit:
            self.connection.commit()


class SQLiteLotAllocationRepository:
    """Preserve exact Decimal lot matches and their broker provenance."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_all(self) -> list[LotAllocation]:
        rows = self.connection.execute(
            "SELECT * FROM lot_allocations "
            "ORDER BY sell_transaction_id, buy_transaction_id"
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def list_by_sell(self, sell_transaction_id: str) -> list[LotAllocation]:
        rows = self.connection.execute(
            "SELECT * FROM lot_allocations WHERE sell_transaction_id = ? "
            "ORDER BY buy_transaction_id",
            (sell_transaction_id,),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def add_many(self, allocations: list[LotAllocation]) -> None:
        self.connection.executemany(
            """INSERT INTO lot_allocations (
            sell_transaction_id, buy_transaction_id, matched_quantity,
            matched_trade_cost, allocated_buy_fee, source, source_reference,
            created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    item.sell_transaction_id,
                    item.buy_transaction_id,
                    str(item.matched_quantity),
                    str(item.matched_trade_cost),
                    str(item.allocated_buy_fee),
                    item.source,
                    item.source_reference,
                    item.created_at.isoformat(),
                )
                for item in allocations
            ],
        )
        if self.auto_commit:
            self.connection.commit()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> LotAllocation:
        values = dict(row)
        for field in ("matched_quantity", "matched_trade_cost", "allocated_buy_fee"):
            values[field] = _decimal(values[field])
        values["created_at"] = datetime.fromisoformat(values["created_at"])
        return LotAllocation.model_validate(values)


class SQLiteStockNetEquityHistoryRepository:
    """Insert-only persistence for isolated historical equity observations."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_between_dates(
        self, start: date, end: date
    ) -> list[HistoricalStockNetEquity]:
        rows = self.connection.execute(
            """SELECT * FROM stock_net_equity_history
            WHERE snapshot_date BETWEEN ? AND ? ORDER BY snapshot_date""",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def insert_many_if_absent(self, rows: list[HistoricalStockNetEquity]) -> int:
        inserted = 0
        for item in rows:
            cursor = self.connection.execute(
                """INSERT INTO stock_net_equity_history VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(snapshot_date) DO NOTHING""",
                (
                    item.snapshot_date.isoformat(),
                    _optional_decimal(item.total_market_value),
                    _optional_decimal(item.pledge_debt),
                    _optional_decimal(item.margin_debt),
                    _optional_decimal(item.total_liabilities),
                    _optional_decimal(item.stock_net_equity),
                    item.quality_status.value,
                    item.source,
                    item.source_reference,
                    item.imported_at.isoformat(),
                ),
            )
            inserted += max(cursor.rowcount, 0)
        if self.auto_commit:
            self.connection.commit()
        return inserted

    def replace(self, row: HistoricalStockNetEquity) -> None:
        cursor = self.connection.execute(
            """UPDATE stock_net_equity_history SET total_market_value = ?,
            pledge_debt = ?, margin_debt = ?, total_liabilities = ?,
            stock_net_equity = ?, quality_status = ?, source = ?,
            source_reference = ?, imported_at = ? WHERE snapshot_date = ?""",
            (
                _optional_decimal(row.total_market_value),
                _optional_decimal(row.pledge_debt),
                _optional_decimal(row.margin_debt),
                _optional_decimal(row.total_liabilities),
                _optional_decimal(row.stock_net_equity),
                row.quality_status.value,
                row.source,
                row.source_reference,
                row.imported_at.isoformat(),
                row.snapshot_date.isoformat(),
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(
                f"Stock Net Equity history missing for {row.snapshot_date}"
            )
        if self.auto_commit:
            self.connection.commit()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> HistoricalStockNetEquity:
        values = dict(row)
        values["snapshot_date"] = date.fromisoformat(values["snapshot_date"])
        values["imported_at"] = datetime.fromisoformat(values["imported_at"])
        for key in (
            "total_market_value",
            "pledge_debt",
            "margin_debt",
            "total_liabilities",
            "stock_net_equity",
        ):
            values[key] = _decimal(values[key]) if values[key] is not None else None
        return HistoricalStockNetEquity.model_validate(values)


def _optional_decimal(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


class SQLiteLiabilityPrincipalEventRepository:
    """Persist principal events with idempotent batch insertion."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_all(self) -> list[LiabilityPrincipalEvent]:
        rows = self.connection.execute(
            "SELECT * FROM liability_principal_events "
            "ORDER BY liability_id, effective_date, sequence, id"
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def list_by_liability(self, liability_id: str) -> list[LiabilityPrincipalEvent]:
        rows = self.connection.execute(
            """SELECT * FROM liability_principal_events WHERE liability_id = ?
            ORDER BY effective_date, sequence, id""",
            (liability_id,),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def insert_many_if_absent(self, events: list[LiabilityPrincipalEvent]) -> int:
        before = (
            self.connection.total_changes
            if hasattr(self.connection, "total_changes")
            else None
        )
        cursor = self.connection.executemany(
            """INSERT INTO liability_principal_events (
            id, liability_id, effective_date, sequence, event_type,
            principal_delta, resulting_principal, source, reference,
            margin_position_id, financed_quantity_delta, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO NOTHING""",
            [
                (
                    event.id,
                    event.liability_id,
                    event.effective_date.isoformat(),
                    event.sequence,
                    event.event_type.value,
                    str(event.principal_delta),
                    (
                        str(event.resulting_principal)
                        if event.resulting_principal is not None
                        else None
                    ),
                    event.source,
                    event.reference,
                    event.margin_position_id,
                    _optional_decimal(event.financed_quantity_delta),
                    event.notes,
                    event.created_at.isoformat(),
                )
                for event in events
            ],
        )
        if self.auto_commit:
            self.connection.commit()
        if before is not None:
            return self.connection.total_changes - before
        return max(cursor.rowcount, 0)

    def replace(self, event: LiabilityPrincipalEvent) -> None:
        cursor = self.connection.execute(
            """UPDATE liability_principal_events SET liability_id = ?,
            effective_date = ?, sequence = ?, event_type = ?, principal_delta = ?,
            resulting_principal = ?, source = ?, reference = ?,
            margin_position_id = ?, financed_quantity_delta = ?, notes = ?,
            created_at = ? WHERE id = ?""",
            (
                event.liability_id,
                event.effective_date.isoformat(),
                event.sequence,
                event.event_type.value,
                str(event.principal_delta),
                (
                    str(event.resulting_principal)
                    if event.resulting_principal is not None
                    else None
                ),
                event.source,
                event.reference,
                event.margin_position_id,
                _optional_decimal(event.financed_quantity_delta),
                event.notes,
                event.created_at.isoformat(),
                event.id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"liability principal event missing: {event.id}")
        if self.auto_commit:
            self.connection.commit()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> LiabilityPrincipalEvent:
        values = dict(row)
        values["effective_date"] = date.fromisoformat(values["effective_date"])
        values["created_at"] = datetime.fromisoformat(values["created_at"])
        values["principal_delta"] = _decimal(values["principal_delta"])
        if values["resulting_principal"] is not None:
            values["resulting_principal"] = _decimal(values["resulting_principal"])
        if values.get("financed_quantity_delta") is not None:
            values["financed_quantity_delta"] = _decimal(
                values["financed_quantity_delta"]
            )
        return LiabilityPrincipalEvent.model_validate(values)


class SQLiteBrokerImportRecordRepository:
    """Persist structured broker provenance without raw statement content."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_all(self) -> list[BrokerImportRecord]:
        rows = self.connection.execute(
            "SELECT * FROM broker_import_records ORDER BY imported_at, id"
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def exists_source(
        self, broker: str, fingerprint: str, row_reference: str, entity_type: str
    ) -> bool:
        row = self.connection.execute(
            """SELECT 1 FROM broker_import_records
            WHERE broker = ? AND source_fingerprint = ?
              AND source_row_reference = ? AND domain_entity_type = ?""",
            (broker, fingerprint, row_reference, entity_type),
        ).fetchone()
        return row is not None

    def add(self, record: BrokerImportRecord) -> None:
        self.connection.execute(
            "INSERT INTO broker_import_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.id,
                record.broker,
                record.source_fingerprint,
                record.source_row_reference,
                record.record_type,
                record.domain_entity_type,
                record.domain_entity_id,
                record.normalized_identity,
                record.imported_at.isoformat(),
                record.notes,
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> BrokerImportRecord:
        values = dict(row)
        values["imported_at"] = datetime.fromisoformat(values["imported_at"])
        return BrokerImportRecord.model_validate(values)


class SQLiteAnnualPnlSnapshotRepository:
    """Persist immutable one-row-per-date annual P/L facts."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def get_by_date(self, snapshot_date: date) -> AnnualPnlSnapshot | None:
        row = self.connection.execute(
            "SELECT * FROM annual_pnl_snapshots WHERE snapshot_date = ?",
            (snapshot_date.isoformat(),),
        ).fetchone()
        return self._from_row(row) if row else None

    def add(self, snapshot: AnnualPnlSnapshot) -> None:
        self.connection.execute(
            """INSERT INTO annual_pnl_snapshots (
            snapshot_date, valuation_date, year, reporting_currency,
            realized_pnl_ytd, unrealized_pnl, dividend_income_ytd,
            financing_cost_ytd, other_cost_ytd, total_pnl_ytd, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                snapshot.snapshot_date.isoformat(),
                snapshot.valuation_date.isoformat(),
                snapshot.year,
                snapshot.reporting_currency.value,
                str(snapshot.realized_pnl_ytd),
                str(snapshot.unrealized_pnl),
                str(snapshot.dividend_income_ytd),
                str(snapshot.financing_cost_ytd),
                str(snapshot.other_cost_ytd),
                str(snapshot.total_pnl_ytd),
                snapshot.created_at.isoformat(),
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    def list_between_dates(self, start: date, end: date) -> list[AnnualPnlSnapshot]:
        rows = self.connection.execute(
            """SELECT * FROM annual_pnl_snapshots WHERE snapshot_date BETWEEN ? AND ?
            ORDER BY snapshot_date""",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def list_for_year(self, year: int) -> list[AnnualPnlSnapshot]:
        rows = self.connection.execute(
            "SELECT * FROM annual_pnl_snapshots WHERE year = ? ORDER BY snapshot_date",
            (year,),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    @staticmethod
    def _from_row(row: sqlite3.Row) -> AnnualPnlSnapshot:
        values = dict(row)
        values["snapshot_date"] = date.fromisoformat(values["snapshot_date"])
        values["valuation_date"] = date.fromisoformat(values["valuation_date"])
        values["created_at"] = datetime.fromisoformat(values["created_at"])
        for key in (
            "realized_pnl_ytd",
            "unrealized_pnl",
            "dividend_income_ytd",
            "financing_cost_ytd",
            "other_cost_ytd",
            "total_pnl_ytd",
        ):
            values[key] = _decimal(values[key])
        return AnnualPnlSnapshot.model_validate(values)

    def replace(self, snapshot: AnnualPnlSnapshot) -> None:
        """Explicit correction path; normal annual generation remains insert-only."""
        cursor = self.connection.execute(
            """UPDATE annual_pnl_snapshots SET valuation_date = ?, year = ?,
            reporting_currency = ?, realized_pnl_ytd = ?, unrealized_pnl = ?,
            dividend_income_ytd = ?, financing_cost_ytd = ?, other_cost_ytd = ?,
            total_pnl_ytd = ? WHERE snapshot_date = ?""",
            (
                snapshot.valuation_date.isoformat(),
                snapshot.year,
                snapshot.reporting_currency.value,
                str(snapshot.realized_pnl_ytd),
                str(snapshot.unrealized_pnl),
                str(snapshot.dividend_income_ytd),
                str(snapshot.financing_cost_ytd),
                str(snapshot.other_cost_ytd),
                str(snapshot.total_pnl_ytd),
                snapshot.snapshot_date.isoformat(),
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"annual snapshot missing for {snapshot.snapshot_date}")
        if self.auto_commit:
            self.connection.commit()


class SQLiteInvestmentCostEventRepository:
    """Persist dated financing and other investment expenses."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def add(self, event: InvestmentCostEvent) -> None:
        self.connection.execute(
            """INSERT INTO investment_cost_events (
            id, event_date, cost_type, amount, currency, description, source,
            margin_position_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event.id,
                event.event_date.isoformat(),
                event.cost_type.value,
                str(event.amount),
                event.currency.value,
                event.description,
                event.source,
                event.margin_position_id,
                event.created_at.isoformat(),
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    def insert_many_if_absent(self, events: list[InvestmentCostEvent]) -> int:
        """Atomically insert new semantic IDs without rewriting existing facts."""
        if not events:
            return 0
        before = (
            self.connection.total_changes
            if hasattr(self.connection, "total_changes")
            else None
        )
        try:
            cursor = self.connection.executemany(
                """INSERT INTO investment_cost_events (
                id, event_date, cost_type, amount, currency, description, source,
                margin_position_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO NOTHING""",
                [
                    (
                        event.id,
                        event.event_date.isoformat(),
                        event.cost_type.value,
                        str(event.amount),
                        event.currency.value,
                        event.description,
                        event.source,
                        event.margin_position_id,
                        event.created_at.isoformat(),
                    )
                    for event in events
                ],
            )
            if self.auto_commit:
                self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        if before is not None:
            return self.connection.total_changes - before
        return max(cursor.rowcount, 0)

    def replace(self, event: InvestmentCostEvent) -> None:
        cursor = self.connection.execute(
            """UPDATE investment_cost_events SET event_date = ?, cost_type = ?,
            amount = ?, currency = ?, description = ?, source = ?,
            margin_position_id = ?, created_at = ? WHERE id = ?""",
            (
                event.event_date.isoformat(),
                event.cost_type.value,
                str(event.amount),
                event.currency.value,
                event.description,
                event.source,
                event.margin_position_id,
                event.created_at.isoformat(),
                event.id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"investment cost event missing: {event.id}")
        if self.auto_commit:
            self.connection.commit()

    def list_between_dates(self, start: date, end: date) -> list[InvestmentCostEvent]:
        rows = self.connection.execute(
            """SELECT * FROM investment_cost_events WHERE event_date BETWEEN ? AND ?
            ORDER BY event_date, id""",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        values = []
        for row in rows:
            item = dict(row)
            item["event_date"] = date.fromisoformat(item["event_date"])
            item["created_at"] = datetime.fromisoformat(item["created_at"])
            item["amount"] = _decimal(item["amount"])
            values.append(InvestmentCostEvent.model_validate(item))
        return values


def _decimal(value: object) -> Decimal:
    return Decimal(str(value))


class SQLiteHoldingRepository:
    """Persist holdings in SQLite."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_all(self) -> list[Holding]:
        rows = self.connection.execute(
            "SELECT * FROM holdings ORDER BY symbol"
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def get_by_id(self, holding_id: str) -> Holding | None:
        row = self.connection.execute(
            "SELECT * FROM holdings WHERE id = ?", (holding_id,)
        ).fetchone()
        return self._from_row(row) if row else None

    def upsert(self, holding: Holding) -> None:
        self.connection.execute(
            """INSERT INTO holdings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET symbol=excluded.symbol, name=excluded.name,
            market=excluded.market, currency=excluded.currency, quantity=excluded.quantity,
            average_cost=excluded.average_cost, holding_type=excluded.holding_type,
            is_pledged=excluded.is_pledged, notes=excluded.notes,
            updated_at=excluded.updated_at""",
            (
                holding.id,
                holding.symbol,
                holding.name,
                holding.market.value,
                holding.currency.value,
                str(holding.quantity),
                str(holding.average_cost),
                holding.holding_type.value,
                int(holding.is_pledged),
                holding.notes,
                holding.created_at.isoformat(),
                holding.updated_at.isoformat(),
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    def delete(self, holding_id: str) -> None:
        self.connection.execute("DELETE FROM holdings WHERE id = ?", (holding_id,))
        if self.auto_commit:
            self.connection.commit()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Holding:
        values = dict(row)
        values["quantity"] = _decimal(values["quantity"])
        values["average_cost"] = _decimal(values["average_cost"])
        values["is_pledged"] = bool(values["is_pledged"])
        values["created_at"] = datetime.fromisoformat(values["created_at"])
        values["updated_at"] = datetime.fromisoformat(values["updated_at"])
        return Holding.model_validate(values)


class SQLiteCorporateActionRepository:
    """Persist corporate actions without interpreting their accounting."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_all(self) -> list[CorporateAction]:
        return self.list_filtered()

    def list_filtered(
        self,
        *,
        symbol: str | None = None,
        end_date: date | None = None,
    ) -> list[CorporateAction]:
        clauses: list[str] = []
        parameters: list[str] = []
        if symbol is not None:
            clauses.append("symbol = ?")
            parameters.append(symbol.strip().upper())
        if end_date is not None:
            clauses.append("effective_date <= ?")
            parameters.append(end_date.isoformat())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.connection.execute(
            f"SELECT * FROM corporate_actions{where} " "ORDER BY effective_date, id",
            parameters,
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def get_by_id(self, action_id: str) -> CorporateAction | None:
        row = self.connection.execute(
            "SELECT * FROM corporate_actions WHERE id = ?", (action_id,)
        ).fetchone()
        return self._from_row(row) if row else None

    def add(self, action: CorporateAction) -> None:
        self.connection.execute(
            """INSERT INTO corporate_actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                action.id,
                action.symbol,
                action.market.value,
                action.effective_date.isoformat(),
                str(action.quantity_multiplier),
                action.source,
                action.reference,
                action.notes,
                action.created_at.isoformat(),
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> CorporateAction:
        values = dict(row)
        values["effective_date"] = date.fromisoformat(values["effective_date"])
        values["quantity_multiplier"] = _decimal(values["quantity_multiplier"])
        values["created_at"] = datetime.fromisoformat(values["created_at"])
        return CorporateAction.model_validate(values)


class SQLiteTransactionRepository:
    """Persist transactions in SQLite."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_all(self) -> list[Transaction]:
        rows = self.connection.execute(
            """SELECT * FROM transactions
            ORDER BY trade_date,
                CASE transaction_type WHEN 'buy' THEN 0 ELSE 1 END,
                id"""
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def get_by_id(self, transaction_id: str) -> Transaction | None:
        row = self.connection.execute(
            "SELECT * FROM transactions WHERE id = ?", (transaction_id,)
        ).fetchone()
        return self._from_row(row) if row else None

    def list_by_symbol(self, symbol: str) -> list[Transaction]:
        rows = self.connection.execute(
            """SELECT * FROM transactions WHERE symbol = ?
            ORDER BY trade_date,
                CASE transaction_type WHEN 'buy' THEN 0 ELSE 1 END,
                id""",
            (symbol.strip().upper(),),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def exists(self, transaction_id: str) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM transactions WHERE id = ?", (transaction_id,)
        ).fetchone()
        return row is not None

    def list_filtered(
        self,
        *,
        symbol: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[Transaction]:
        clauses: list[str] = []
        parameters: list[str] = []
        if symbol is not None:
            clauses.append("symbol = ?")
            parameters.append(symbol.strip().upper())
        if start_date is not None:
            clauses.append("trade_date >= ?")
            parameters.append(start_date.isoformat())
        if end_date is not None:
            clauses.append("trade_date <= ?")
            parameters.append(end_date.isoformat())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.connection.execute(
            "SELECT * FROM transactions"
            f"{where} ORDER BY trade_date, "
            "CASE transaction_type WHEN 'buy' THEN 0 ELSE 1 END, id",
            parameters,
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def upsert(self, transaction: Transaction) -> None:
        self.connection.execute(
            """INSERT INTO transactions (
            id, symbol, market, transaction_type, trade_date, settlement_date,
            quantity, price, gross_amount, fees, taxes, currency, notes, created_at,
            financing_type, broker_order) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET symbol=excluded.symbol, market=excluded.market,
            transaction_type=excluded.transaction_type, trade_date=excluded.trade_date,
            settlement_date=excluded.settlement_date, quantity=excluded.quantity,
            price=excluded.price, gross_amount=excluded.gross_amount,
            fees=excluded.fees, taxes=excluded.taxes,
            currency=excluded.currency, notes=excluded.notes,
            financing_type=excluded.financing_type,
            broker_order=excluded.broker_order""",
            (
                transaction.id,
                transaction.symbol,
                transaction.market.value,
                transaction.transaction_type.value,
                transaction.trade_date.isoformat(),
                transaction.settlement_date.isoformat(),
                str(transaction.quantity),
                str(transaction.price),
                _optional_decimal(transaction.gross_amount),
                str(transaction.fees),
                str(transaction.taxes),
                transaction.currency.value,
                transaction.notes,
                datetime.now().isoformat(),
                (
                    transaction.financing_type.value
                    if transaction.financing_type is not None
                    else None
                ),
                transaction.broker_order,
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    def add(self, transaction: Transaction) -> None:
        self.connection.execute(
            """INSERT INTO transactions (
            id, symbol, market, transaction_type, trade_date, settlement_date,
            quantity, price, gross_amount, fees, taxes, currency, notes, created_at,
            financing_type, broker_order) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                transaction.id,
                transaction.symbol,
                transaction.market.value,
                transaction.transaction_type.value,
                transaction.trade_date.isoformat(),
                transaction.settlement_date.isoformat(),
                str(transaction.quantity),
                str(transaction.price),
                _optional_decimal(transaction.gross_amount),
                str(transaction.fees),
                str(transaction.taxes),
                transaction.currency.value,
                transaction.notes,
                datetime.now().isoformat(),
                (
                    transaction.financing_type.value
                    if transaction.financing_type is not None
                    else None
                ),
                transaction.broker_order,
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    def delete(self, transaction_id: str) -> None:
        self.connection.execute(
            "DELETE FROM transactions WHERE id = ?", (transaction_id,)
        )
        if self.auto_commit:
            self.connection.commit()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Transaction:
        values = dict(row)
        values.pop("created_at")
        for key in ("quantity", "price", "fees", "taxes"):
            values[key] = _decimal(values[key])
        values["gross_amount"] = (
            _decimal(values["gross_amount"])
            if values.get("gross_amount") is not None
            else None
        )
        values["trade_date"] = date.fromisoformat(values["trade_date"])
        values["settlement_date"] = date.fromisoformat(values["settlement_date"])
        return Transaction.model_validate(values)


class SQLiteDividendRepository:
    """Persist dividends in SQLite."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def list_all(self) -> list[Dividend]:
        rows = self.connection.execute(
            "SELECT * FROM dividends ORDER BY ex_dividend_date, id"
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def get_by_id(self, dividend_id: str) -> Dividend | None:
        row = self.connection.execute(
            "SELECT * FROM dividends WHERE id = ?", (dividend_id,)
        ).fetchone()
        return self._from_row(row) if row else None

    def list_by_symbol(self, symbol: str) -> list[Dividend]:
        rows = self.connection.execute(
            "SELECT * FROM dividends WHERE symbol = ? ORDER BY ex_dividend_date, id",
            (symbol.strip().upper(),),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def upsert(self, dividend: Dividend) -> None:
        self.connection.execute(
            """INSERT INTO dividends VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET payment_date=excluded.payment_date,
            amount_per_share=excluded.amount_per_share,
            shares_eligible=excluded.shares_eligible, gross_amount=excluded.gross_amount,
            withholding_tax=excluded.withholding_tax, net_amount=excluded.net_amount,
            status=excluded.status""",
            (
                dividend.id,
                dividend.symbol,
                dividend.market.value,
                dividend.ex_dividend_date.isoformat(),
                dividend.payment_date.isoformat() if dividend.payment_date else None,
                str(dividend.amount_per_share),
                dividend.currency.value,
                str(dividend.shares_eligible),
                str(dividend.gross_amount),
                str(dividend.withholding_tax),
                str(dividend.net_amount),
                dividend.status.value,
                datetime.now().isoformat(),
            ),
        )
        self.connection.commit()

    def delete(self, dividend_id: str) -> None:
        self.connection.execute("DELETE FROM dividends WHERE id = ?", (dividend_id,))
        self.connection.commit()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Dividend:
        values = dict(row)
        values.pop("created_at")
        for key in (
            "amount_per_share",
            "shares_eligible",
            "gross_amount",
            "withholding_tax",
            "net_amount",
        ):
            values[key] = _decimal(values[key])
        values["ex_dividend_date"] = date.fromisoformat(values["ex_dividend_date"])
        if values["payment_date"]:
            values["payment_date"] = date.fromisoformat(values["payment_date"])
        return Dividend.model_validate(values)


class SQLiteDividendEventRepository:
    """Persist normalized official dividend events without partial replacement."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def upsert_many(self, events: list[DividendEvent]) -> int:
        self.connection.executemany(
            """INSERT INTO dividend_events VALUES
            (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_event_id) DO UPDATE SET
                symbol=excluded.symbol, market=excluded.market, name=excluded.name,
                dividend_year=excluded.dividend_year,
                ex_dividend_date=excluded.ex_dividend_date,
                record_date=excluded.record_date,
                payment_date=COALESCE(
                    excluded.payment_date, dividend_events.payment_date
                ),
                cash_dividend_per_share=excluded.cash_dividend_per_share,
                stock_dividend_per_share=excluded.stock_dividend_per_share,
                source=excluded.source,
                source_updated_at=excluded.source_updated_at,
                fetched_at=excluded.fetched_at""",
            [
                (
                    item.source_event_id,
                    item.symbol,
                    item.market.value,
                    item.name,
                    item.dividend_year,
                    item.ex_dividend_date.isoformat(),
                    item.record_date.isoformat() if item.record_date else None,
                    item.payment_date.isoformat() if item.payment_date else None,
                    (
                        str(item.cash_dividend_per_share)
                        if item.cash_dividend_per_share is not None
                        else None
                    ),
                    (
                        str(item.stock_dividend_per_share)
                        if item.stock_dividend_per_share is not None
                        else None
                    ),
                    item.source,
                    (
                        item.source_updated_at.isoformat()
                        if item.source_updated_at
                        else None
                    ),
                    item.fetched_at.isoformat(),
                )
                for item in events
            ],
        )
        if self.auto_commit:
            self.connection.commit()
        return len(events)

    def list_filtered(
        self,
        *,
        symbol: str | None = None,
        market: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        year: int | None = None,
    ) -> list[DividendEvent]:
        clauses: list[str] = []
        values: list[object] = []
        for column, value in (("symbol", symbol), ("market", market)):
            if value is not None:
                clauses.append(f"{column} = ?")
                values.append(value.strip().upper())
        if start_date is not None:
            clauses.append("ex_dividend_date >= ?")
            values.append(start_date.isoformat())
        if end_date is not None:
            clauses.append("ex_dividend_date <= ?")
            values.append(end_date.isoformat())
        if year is not None:
            clauses.append("dividend_year = ?")
            values.append(year)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.connection.execute(
            "SELECT * FROM dividend_events"
            + where
            + " ORDER BY ex_dividend_date, symbol, source_event_id",
            tuple(values),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    @staticmethod
    def _from_row(row: sqlite3.Row) -> DividendEvent:
        return DividendEvent.model_validate(dict(row))


class SQLiteLiabilityRepository:
    """Persist liabilities in SQLite."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_all(self) -> list[Liability]:
        rows = self.connection.execute(
            "SELECT * FROM liabilities ORDER BY liability_type, id"
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def get_by_id(self, liability_id: str) -> Liability | None:
        row = self.connection.execute(
            "SELECT * FROM liabilities WHERE id = ?", (liability_id,)
        ).fetchone()
        return self._from_row(row) if row else None

    def upsert(self, liability: Liability) -> None:
        self.connection.execute(
            """INSERT INTO liabilities (
            id, liability_type, principal, annual_interest_rate, currency,
            start_date, maturity_date, collateral_description, notes, created_at,
            financed_symbol, financed_quantity
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET liability_type=excluded.liability_type,
            principal=excluded.principal, annual_interest_rate=excluded.annual_interest_rate,
            currency=excluded.currency, start_date=excluded.start_date,
            maturity_date=excluded.maturity_date,
            collateral_description=excluded.collateral_description,
            financed_symbol=excluded.financed_symbol,
            financed_quantity=excluded.financed_quantity, notes=excluded.notes""",
            (
                liability.id,
                liability.liability_type.value,
                str(liability.principal),
                (
                    str(liability.annual_interest_rate)
                    if liability.annual_interest_rate is not None
                    else None
                ),
                liability.currency.value,
                liability.start_date.isoformat() if liability.start_date else None,
                (
                    liability.maturity_date.isoformat()
                    if liability.maturity_date
                    else None
                ),
                liability.collateral_description,
                liability.notes,
                datetime.now().isoformat(),
                liability.financed_symbol,
                (
                    str(liability.financed_quantity)
                    if liability.financed_quantity is not None
                    else None
                ),
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    def delete(self, liability_id: str) -> None:
        self.connection.execute("DELETE FROM liabilities WHERE id = ?", (liability_id,))
        if self.auto_commit:
            self.connection.commit()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Liability:
        values = dict(row)
        values.pop("created_at")
        values["principal"] = _decimal(values["principal"])
        if values["annual_interest_rate"] is not None:
            values["annual_interest_rate"] = _decimal(values["annual_interest_rate"])
        if values.get("financed_quantity") is not None:
            values["financed_quantity"] = _decimal(values["financed_quantity"])
        if values["start_date"]:
            values["start_date"] = date.fromisoformat(values["start_date"])
        if values["maturity_date"]:
            values["maturity_date"] = date.fromisoformat(values["maturity_date"])
        return Liability.model_validate(values)


class SQLiteMarginFinancingPositionRepository:
    """Persist current per-symbol projections beneath one margin liability."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_all(self) -> list[MarginFinancingPosition]:
        rows = self.connection.execute(
            "SELECT * FROM margin_financing_positions "
            "ORDER BY liability_id, market, symbol"
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def list_by_liability(self, liability_id: str) -> list[MarginFinancingPosition]:
        rows = self.connection.execute(
            """SELECT * FROM margin_financing_positions WHERE liability_id = ?
            ORDER BY market, symbol""",
            (liability_id,),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def get(
        self, liability_id: str, market: str, symbol: str
    ) -> MarginFinancingPosition | None:
        row = self.connection.execute(
            """SELECT * FROM margin_financing_positions
            WHERE liability_id = ? AND market = ? AND symbol = ?""",
            (liability_id, market, symbol.upper()),
        ).fetchone()
        return self._from_row(row) if row else None

    def upsert(self, position: MarginFinancingPosition) -> None:
        self.connection.execute(
            """INSERT INTO margin_financing_positions (
            id, liability_id, market, symbol, currency, principal,
            financed_quantity, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(liability_id, market, symbol) DO UPDATE SET
            principal=excluded.principal,
            financed_quantity=excluded.financed_quantity,
            updated_at=excluded.updated_at""",
            (
                position.id,
                position.liability_id,
                position.market.value,
                position.symbol,
                position.currency.value,
                str(position.principal),
                str(position.financed_quantity),
                position.created_at.isoformat(),
                position.updated_at.isoformat(),
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> MarginFinancingPosition:
        values = dict(row)
        values["principal"] = _decimal(values["principal"])
        values["financed_quantity"] = _decimal(values["financed_quantity"])
        values["created_at"] = _utc_datetime(values["created_at"])
        values["updated_at"] = _utc_datetime(values["updated_at"])
        return MarginFinancingPosition.model_validate(values)


class SQLiteSnapshotRepository:
    """Persist immutable daily snapshots in SQLite."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def get_by_date(self, snapshot_date: date) -> DailySnapshot | None:
        row = self.connection.execute(
            "SELECT * FROM daily_snapshots WHERE snapshot_date = ?",
            (snapshot_date.isoformat(),),
        ).fetchone()
        return self._from_row(row) if row else None

    def get_latest(self) -> DailySnapshot | None:
        row = self.connection.execute(
            "SELECT * FROM daily_snapshots ORDER BY snapshot_date DESC LIMIT 1"
        ).fetchone()
        return self._from_row(row) if row else None

    def get_latest_on_or_before(self, snapshot_date: date) -> DailySnapshot | None:
        row = self.connection.execute(
            """SELECT * FROM daily_snapshots WHERE snapshot_date <= ?
            ORDER BY snapshot_date DESC LIMIT 1""",
            (snapshot_date.isoformat(),),
        ).fetchone()
        return self._from_row(row) if row else None

    def get_highest(self) -> DailySnapshot | None:
        row = self.connection.execute(
            """SELECT * FROM daily_snapshots
            ORDER BY CAST(high_water_mark AS NUMERIC) DESC LIMIT 1"""
        ).fetchone()
        return self._from_row(row) if row else None

    def get_highest_before(self, snapshot_date: date) -> DailySnapshot | None:
        row = self.connection.execute(
            """SELECT * FROM daily_snapshots WHERE snapshot_date < ?
            ORDER BY CAST(high_water_mark AS NUMERIC) DESC LIMIT 1""",
            (snapshot_date.isoformat(),),
        ).fetchone()
        return self._from_row(row) if row else None

    def list_between_dates(self, start: date, end: date) -> list[DailySnapshot]:
        rows = self.connection.execute(
            """SELECT * FROM daily_snapshots
            WHERE snapshot_date BETWEEN ? AND ? ORDER BY snapshot_date""",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def add(self, snapshot: DailySnapshot) -> None:
        self.connection.execute(
            "INSERT INTO daily_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                snapshot.snapshot_date.isoformat(),
                str(snapshot.total_market_value),
                str(snapshot.total_cost_basis),
                str(snapshot.total_unrealized_pnl),
                str(snapshot.total_liabilities),
                str(snapshot.net_asset_value),
                str(snapshot.leverage_ratio),
                str(snapshot.high_water_mark),
                str(snapshot.drawdown),
                snapshot.created_at.isoformat(),
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    def replace(self, snapshot: DailySnapshot) -> None:
        """Replace the one aggregate row at this snapshot's date."""
        self.connection.execute(
            "DELETE FROM daily_snapshots WHERE snapshot_date = ?",
            (snapshot.snapshot_date.isoformat(),),
        )
        self.add(snapshot)

    @staticmethod
    def _from_row(row: sqlite3.Row) -> DailySnapshot:
        values = dict(row)
        values["snapshot_date"] = date.fromisoformat(values["snapshot_date"])
        values["created_at"] = datetime.fromisoformat(values["created_at"])
        for key in (
            "total_market_value",
            "total_cost_basis",
            "total_unrealized_pnl",
            "total_liabilities",
            "net_asset_value",
            "leverage_ratio",
            "high_water_mark",
            "drawdown",
        ):
            values[key] = _decimal(values[key])
        return DailySnapshot.model_validate(values)


class SQLitePriceQuoteRepository:
    """Persist normalized end-of-day price quotes in SQLite."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def upsert_many(self, quotes: list[PriceQuote]) -> None:
        self.connection.executemany(
            """INSERT INTO price_quotes VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, market, trade_date) DO UPDATE SET
            close_price=excluded.close_price,
            previous_close=excluded.previous_close,
            currency=excluded.currency,
            source=excluded.source,
            fetched_at=excluded.fetched_at""",
            [
                (
                    quote.symbol,
                    quote.market.value,
                    quote.trade_date.isoformat(),
                    str(quote.close_price),
                    (
                        str(quote.previous_close)
                        if quote.previous_close is not None
                        else None
                    ),
                    quote.currency.value,
                    quote.source,
                    quote.fetched_at.isoformat(),
                )
                for quote in quotes
            ],
        )
        if self.auto_commit:
            self.connection.commit()

    def replace_many_for_date(self, trade_date: date, quotes: list[PriceQuote]) -> None:
        """Replace the complete normalized quote set for one date."""
        self.connection.execute(
            "DELETE FROM price_quotes WHERE trade_date = ?",
            (trade_date.isoformat(),),
        )
        self.upsert_many(quotes)

    def list_by_date(self, trade_date: date) -> list[PriceQuote]:
        rows = self.connection.execute(
            """SELECT * FROM price_quotes WHERE trade_date = ?
            ORDER BY market, symbol""",
            (trade_date.isoformat(),),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def get_latest(self, symbol: str, market: str) -> PriceQuote | None:
        row = self.connection.execute(
            """SELECT * FROM price_quotes WHERE symbol = ? AND market = ?
            ORDER BY trade_date DESC LIMIT 1""",
            (symbol.strip().upper(), market),
        ).fetchone()
        return self._from_row(row) if row else None

    def get_latest_on_or_before(
        self, symbol: str, market: str, trade_date: date
    ) -> PriceQuote | None:
        """Return the newest persisted quote not later than the cutoff date."""
        row = self.connection.execute(
            """SELECT * FROM price_quotes
            WHERE symbol = ? AND market = ? AND trade_date <= ?
            ORDER BY trade_date DESC LIMIT 1""",
            (symbol.strip().upper(), market, trade_date.isoformat()),
        ).fetchone()
        return self._from_row(row) if row else None

    def get_latest_date(self) -> date | None:
        """Return the newest persisted quote date across all markets."""
        row = self.connection.execute(
            "SELECT MAX(trade_date) FROM price_quotes"
        ).fetchone()
        return date.fromisoformat(row[0]) if row and row[0] else None

    @staticmethod
    def _from_row(row: sqlite3.Row) -> PriceQuote:
        values = dict(row)
        values["trade_date"] = date.fromisoformat(values["trade_date"])
        values["fetched_at"] = datetime.fromisoformat(values["fetched_at"])
        values["close_price"] = _decimal(values["close_price"])
        if values["previous_close"] is not None:
            values["previous_close"] = _decimal(values["previous_close"])
        return PriceQuote.model_validate(values)


class SQLiteFxRateRepository:
    """Persist positive native-to-reporting currency rates."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def upsert(self, rate: FxRate) -> None:
        self.connection.execute(
            """INSERT INTO fx_rates VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(base_currency, quote_currency, rate_date, source)
            DO UPDATE SET rate=excluded.rate, fetched_at=excluded.fetched_at""",
            (
                rate.base_currency.value,
                rate.quote_currency.value,
                rate.rate_date.isoformat(),
                str(rate.rate),
                rate.source,
                rate.fetched_at.isoformat(),
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    def insert_if_absent(self, rate: FxRate) -> bool:
        """Insert one observation without modifying an existing source row."""
        cursor = self.connection.execute(
            """INSERT INTO fx_rates VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(base_currency, quote_currency, rate_date, source)
            DO NOTHING""",
            (
                rate.base_currency.value,
                rate.quote_currency.value,
                rate.rate_date.isoformat(),
                str(rate.rate),
                rate.source,
                rate.fetched_at.isoformat(),
            ),
        )
        if self.auto_commit:
            self.connection.commit()
        return cursor.rowcount == 1

    def list_between(
        self,
        base_currency: str,
        quote_currency: str,
        start_date: date,
        end_date: date,
    ) -> list[FxRate]:
        rows = self.connection.execute(
            """SELECT * FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ?
              AND rate_date BETWEEN ? AND ?
            ORDER BY rate_date, source""",
            (
                base_currency,
                quote_currency,
                start_date.isoformat(),
                end_date.isoformat(),
            ),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def get_latest_on_or_before(
        self,
        base_currency: str,
        quote_currency: str,
        rate_date: date,
    ) -> FxRate | None:
        row = self.connection.execute(
            """SELECT * FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ? AND rate_date <= ?
            ORDER BY rate_date DESC, source LIMIT 1""",
            (base_currency, quote_currency, rate_date.isoformat()),
        ).fetchone()
        if row is None:
            return None
        return self._from_row(row)

    @staticmethod
    def _from_row(row: sqlite3.Row) -> FxRate:
        values = dict(row)
        values["rate_date"] = date.fromisoformat(values["rate_date"])
        values["rate"] = _decimal(values["rate"])
        values["fetched_at"] = datetime.fromisoformat(values["fetched_at"])
        return FxRate.model_validate(values)


class SQLitePositionSnapshotRepository:
    """Persist one position valuation per holding and snapshot date."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def add_many(self, snapshots: list[PositionSnapshot]) -> None:
        self.connection.executemany(
            """INSERT INTO position_snapshots (
                snapshot_date, holding_id, symbol, market, native_currency,
                quote_date, fx_rate, fx_rate_date, quantity, average_cost,
                close_price, cost_basis, market_value, unrealized_pnl,
                unrealized_return, portfolio_weight, daily_value_change,
                daily_return
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    item.snapshot_date.isoformat(),
                    item.holding_id,
                    item.symbol,
                    item.market.value,
                    item.native_currency.value,
                    (
                        item.quote_date.isoformat()
                        if item.quote_date is not None
                        else None
                    ),
                    str(item.fx_rate),
                    (
                        item.fx_rate_date.isoformat()
                        if item.fx_rate_date is not None
                        else None
                    ),
                    str(item.quantity),
                    str(item.average_cost),
                    str(item.close_price),
                    str(item.cost_basis),
                    str(item.market_value),
                    str(item.unrealized_pnl),
                    str(item.unrealized_return),
                    str(item.portfolio_weight),
                    str(item.daily_value_change),
                    str(item.daily_return) if item.daily_return is not None else None,
                )
                for item in snapshots
            ],
        )
        if self.auto_commit:
            self.connection.commit()

    def replace_many(
        self, snapshot_date: date, snapshots: list[PositionSnapshot]
    ) -> None:
        """Replace every holding-grain row for one snapshot date."""
        self.connection.execute(
            "DELETE FROM position_snapshots WHERE snapshot_date = ?",
            (snapshot_date.isoformat(),),
        )
        self.add_many(snapshots)

    def list_by_date(self, snapshot_date: date) -> list[PositionSnapshot]:
        rows = self.connection.execute(
            """SELECT * FROM position_snapshots
            WHERE snapshot_date = ? ORDER BY symbol, holding_id""",
            (snapshot_date.isoformat(),),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def list_between_dates(self, start: date, end: date) -> list[PositionSnapshot]:
        """Return persisted position movements for an inclusive date range."""
        rows = self.connection.execute(
            """SELECT * FROM position_snapshots
            WHERE snapshot_date BETWEEN ? AND ?
            ORDER BY snapshot_date, symbol, holding_id""",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def get_latest_date(self) -> date | None:
        """Return the newest holding-level snapshot date."""
        row = self.connection.execute(
            "SELECT MAX(snapshot_date) FROM position_snapshots"
        ).fetchone()
        return date.fromisoformat(row[0]) if row and row[0] else None

    @staticmethod
    def _from_row(row: sqlite3.Row) -> PositionSnapshot:
        values = dict(row)
        values["snapshot_date"] = date.fromisoformat(values["snapshot_date"])
        if values.get("quote_date"):
            values["quote_date"] = date.fromisoformat(values["quote_date"])
        if values.get("fx_rate_date"):
            values["fx_rate_date"] = date.fromisoformat(values["fx_rate_date"])
        for key in (
            "fx_rate",
            "quantity",
            "average_cost",
            "close_price",
            "cost_basis",
            "market_value",
            "unrealized_pnl",
            "unrealized_return",
            "portfolio_weight",
            "daily_value_change",
        ):
            values[key] = _decimal(values[key])
        if values["daily_return"] is not None:
            values["daily_return"] = _decimal(values["daily_return"])
        return PositionSnapshot.model_validate(values)


class SQLiteWatchlistRepository:
    """Persist manually selected watchlist instruments."""

    def __init__(
        self, connection: sqlite3.Connection, *, auto_commit: bool = True
    ) -> None:
        self.connection = connection
        self.auto_commit = auto_commit

    def list_all(self) -> list[WatchlistItem]:
        rows = self.connection.execute(
            "SELECT * FROM watchlist ORDER BY symbol, market"
        ).fetchall()
        return [self._from_row(row) for row in rows]

    def get(self, symbol: str, market: str | None = None) -> WatchlistItem | None:
        query = "SELECT * FROM watchlist WHERE symbol = ?"
        parameters: tuple[str, ...] = (symbol.strip().upper(),)
        if market is not None:
            query += " AND market = ?"
            parameters += (market,)
        query += " ORDER BY market LIMIT 1"
        row = self.connection.execute(query, parameters).fetchone()
        return self._from_row(row) if row else None

    def add(self, item: WatchlistItem) -> None:
        self.connection.execute(
            "INSERT INTO watchlist VALUES (?, ?, ?, ?, ?, ?)",
            (
                item.symbol,
                item.market.value,
                item.display_name,
                str(item.target_price) if item.target_price is not None else None,
                (
                    str(item.buy_below_price)
                    if item.buy_below_price is not None
                    else None
                ),
                item.notes,
            ),
        )
        if self.auto_commit:
            self.connection.commit()

    def update(self, item: WatchlistItem) -> WatchlistItem | None:
        # The four SQL fragments are fixed. None means the caller omitted a field.
        fields = (
            ("display_name = ?", item.display_name),
            ("target_price = ?", item.target_price),
            ("buy_below_price = ?", item.buy_below_price),
            ("notes = ?", item.notes),
        )
        updates = [
            (assignment, str(value))
            for assignment, value in fields
            if value is not None
        ]
        if not updates:
            return self.get(item.symbol, item.market.value)
        assignments, values = zip(*updates, strict=True)
        row = self.connection.execute(
            f"UPDATE watchlist SET {', '.join(assignments)} "
            "WHERE symbol = ? AND market = ? RETURNING *",
            (*values, item.symbol, item.market.value),
        ).fetchone()
        if self.auto_commit:
            self.connection.commit()
        return self._from_row(row) if row else None

    def remove(self, symbol: str, market: str | None = None) -> bool:
        query = "DELETE FROM watchlist WHERE symbol = ?"
        parameters: tuple[str, ...] = (symbol.strip().upper(),)
        if market is not None:
            query += " AND market = ?"
            parameters += (market,)
        cursor = self.connection.execute(query, parameters)
        if self.auto_commit:
            self.connection.commit()
        return cursor.rowcount > 0

    @staticmethod
    def _from_row(row: sqlite3.Row) -> WatchlistItem:
        values = dict(row)
        for key in ("target_price", "buy_below_price"):
            if values[key] is not None:
                values[key] = _decimal(values[key])
        return WatchlistItem.model_validate(values)


class SQLiteReportDeliveryRepository:
    """Persist idempotent report-delivery outcomes."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def claim(self, report_type: str, report_date: date, recipient: str) -> bool:
        """Atomically claim a new or previously failed delivery."""
        cursor = self.connection.execute(
            """INSERT INTO report_deliveries
            (id, report_type, report_date, recipient, status, sent_at,
             error_message, created_at)
            VALUES (?, ?, ?, ?, 'SENDING', NULL, NULL, datetime('now'))
            ON CONFLICT(report_type, report_date, recipient) DO UPDATE SET
                status = 'SENDING',
                sent_at = NULL,
                error_message = NULL
            WHERE report_deliveries.status = 'FAILED'""",
            (str(uuid4()), report_type, report_date.isoformat(), recipient),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def mark_sent(
        self, report_type: str, report_date: date, recipient: str, sent_at: datetime
    ) -> None:
        self._upsert(
            report_type,
            report_date,
            recipient,
            "SENT",
            sent_at.isoformat(),
            None,
        )

    def mark_failed(
        self, report_type: str, report_date: date, recipient: str, error: str
    ) -> None:
        self._upsert(report_type, report_date, recipient, "FAILED", None, error)

    def _upsert(
        self,
        report_type: str,
        report_date: date,
        recipient: str,
        status: str,
        sent_at: str | None,
        error_message: str | None,
    ) -> None:
        self.connection.execute(
            """INSERT INTO report_deliveries
            (id, report_type, report_date, recipient, status, sent_at,
             error_message, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(report_type, report_date, recipient) DO UPDATE SET
                status = excluded.status,
                sent_at = excluded.sent_at,
                error_message = excluded.error_message""",
            (
                str(uuid4()),
                report_type,
                report_date.isoformat(),
                recipient,
                status,
                sent_at,
                error_message,
            ),
        )
        self.connection.commit()
