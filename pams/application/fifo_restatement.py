"""Controlled multi-sale FIFO restatement for one financing cost pool."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from hashlib import sha256

from domain import (
    AnnualPnlSnapshot,
    DailySnapshot,
    FinancingType,
    LotAllocation,
    PositionSnapshot,
    Transaction,
    TransactionCostPoolOpening,
    TransactionType,
)
from pams.application.annual_pnl import AnnualPnlUseCase
from repositories.postgresql import (
    PostgreSQLAnnualPnlSnapshotRepository,
    PostgreSQLHoldingRepository,
    PostgreSQLLotAllocationRepository,
    PostgreSQLPositionSnapshotRepository,
    PostgreSQLSnapshotRepository,
    PostgreSQLTransactionCostPoolOpeningRepository,
    PostgreSQLTransactionRepository,
)
from repositories.sqlite import (
    SQLiteAnnualPnlSnapshotRepository,
    SQLiteHoldingRepository,
    SQLiteLotAllocationRepository,
    SQLitePositionSnapshotRepository,
    SQLiteSnapshotRepository,
    SQLiteTransactionCostPoolOpeningRepository,
    SQLiteTransactionRepository,
)
from services import TransactionEngine


class FifoRestatementError(ValueError):
    """Reviewed FIFO source facts no longer match persisted state."""


@dataclass(frozen=True)
class TransactionCorrection:
    transaction_id: str
    expected_financing_type: FinancingType | None
    corrected_financing_type: FinancingType | None
    expected_fee: Decimal
    corrected_fee: Decimal


@dataclass(frozen=True)
class FifoRestatementRequest:
    symbol: str
    market: str
    opening: TransactionCostPoolOpening
    transaction_corrections: tuple[TransactionCorrection, ...]
    allocations: tuple[LotAllocation, ...]
    first_affected_date: date
    expected_latest_snapshot: date
    expected_margin_quantity: Decimal
    expected_margin_cost_basis: Decimal
    expected_margin_average_cost: Decimal
    expected_remaining_buy_fees: Decimal
    expected_aggregate_principal: Decimal
    expected_symbol_principal: Decimal
    expected_other_principal: Decimal
    audit_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class FifoSaleResult:
    transaction_id: str
    broker_order: str | None
    quantity: Decimal
    matched_trade_cost: Decimal
    gross_proceeds: Decimal
    sell_fee: Decimal
    tax: Decimal
    realized_pnl: Decimal
    allocations: tuple[LotAllocation, ...]


@dataclass(frozen=True)
class FifoRestatementPlan:
    fingerprint: str
    canonical_payload: str
    transactions: tuple[tuple[Transaction, Transaction], ...]
    opening: TransactionCostPoolOpening | None
    allocations: tuple[LotAllocation, ...]
    holding: tuple[object, object]
    positions: tuple[
        tuple[date, tuple[PositionSnapshot, ...], tuple[PositionSnapshot, ...]], ...
    ]
    daily: tuple[tuple[DailySnapshot, DailySnapshot], ...]
    annual: tuple[tuple[AnnualPnlSnapshot, AnnualPnlSnapshot], ...]
    sales: tuple[FifoSaleResult, ...]
    remaining_buy_fees: Decimal
    principal_fingerprint: tuple[Decimal, Decimal, Decimal]
    audit_notes: tuple[str, ...]
    already_applied: bool = False


_VOLATILE_FINGERPRINT_FIELDS = {"created_at", "updated_at", "imported_at"}


def _canonical_value(value: object) -> object:
    """Convert accounting state to stable, JSON-compatible fingerprint data."""
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="python")
    elif is_dataclass(value):
        value = asdict(value)
    if isinstance(value, dict):
        return {
            str(key): _canonical_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if str(key) not in _VOLATILE_FINGERPRINT_FIELDS
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat(timespec="microseconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Enum):
        return str(value.value)
    return value


def _canonical_json(value: object) -> str:
    return json.dumps(
        _canonical_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


class FifoRestatementUseCase:
    """Preview and atomically apply one source-controlled FIFO restatement."""

    def __init__(self, connection: object, repositories: object) -> None:
        self.connection = connection
        self.repos = repositories
        postgres = getattr(connection, "backend", None) == "postgresql"
        namespace = (
            (
                PostgreSQLTransactionRepository,
                PostgreSQLLotAllocationRepository,
                PostgreSQLTransactionCostPoolOpeningRepository,
                PostgreSQLHoldingRepository,
                PostgreSQLPositionSnapshotRepository,
                PostgreSQLSnapshotRepository,
                PostgreSQLAnnualPnlSnapshotRepository,
            )
            if postgres
            else (
                SQLiteTransactionRepository,
                SQLiteLotAllocationRepository,
                SQLiteTransactionCostPoolOpeningRepository,
                SQLiteHoldingRepository,
                SQLitePositionSnapshotRepository,
                SQLiteSnapshotRepository,
                SQLiteAnnualPnlSnapshotRepository,
            )
        )
        self.transactions = namespace[0](connection, auto_commit=False)
        self.allocations = namespace[1](connection, auto_commit=False)
        self.openings = namespace[2](connection, auto_commit=False)
        self.holdings = namespace[3](connection, auto_commit=False)
        self.positions = namespace[4](connection, auto_commit=False)
        self.daily = namespace[5](connection, auto_commit=False)
        self.annual = namespace[6](connection, auto_commit=False)

    def preview(self, request: FifoRestatementRequest) -> FifoRestatementPlan:
        return self._build_plan(request)

    def apply(
        self, request: FifoRestatementRequest, *, reviewed_fingerprint: str
    ) -> FifoRestatementPlan:
        with self._transaction():
            plan = self._build_plan(request)
            if plan.fingerprint != reviewed_fingerprint:
                raise FifoRestatementError("Production changed since reviewed dry-run")
            if plan.already_applied:
                return plan
            for _, corrected in plan.transactions:
                self.transactions.upsert(corrected)
            if plan.opening is not None:
                self.openings.delete(plan.opening)
            self.allocations.add_many(list(plan.allocations))
            self.holdings.upsert(plan.holding[1])
            for when, _, corrected in plan.positions:
                self.positions.replace_many(when, list(corrected))
            for _, corrected in plan.daily:
                self.daily.replace(corrected)
            for _, corrected in plan.annual:
                self.annual.replace(corrected)
            asserted = self._build_plan(request)
            if not asserted.already_applied:
                raise FifoRestatementError("Post-write idempotency assertion failed")
            return plan

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        if getattr(self.connection, "backend", None) == "postgresql":
            self.connection.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        else:
            self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            self.connection.rollback()
            raise
        else:
            self.connection.commit()

    def _build_plan(self, request: FifoRestatementRequest) -> FifoRestatementPlan:
        all_transactions = self.transactions.list_all()
        by_id = {item.id: item for item in all_transactions}
        replacements: dict[str, Transaction] = {}
        transaction_changes: list[tuple[Transaction, Transaction]] = []
        for correction in request.transaction_corrections:
            current = by_id.get(correction.transaction_id)
            if current is None:
                raise FifoRestatementError(
                    f"Transaction is missing: {correction.transaction_id}"
                )
            if current.financing_type not in (
                correction.expected_financing_type,
                correction.corrected_financing_type,
            ) or current.fees not in (
                correction.expected_fee,
                correction.corrected_fee,
            ):
                raise FifoRestatementError(
                    f"Transaction precondition changed: {current.id}"
                )
            corrected = current.model_copy(
                update={
                    "financing_type": correction.corrected_financing_type,
                    "fees": correction.corrected_fee,
                }
            )
            replacements[current.id] = corrected
            if corrected != current:
                transaction_changes.append((current, corrected))
        proposed_transactions = [
            replacements.get(item.id, item) for item in all_transactions
        ]

        current_openings = self.openings.list_all()
        matching_opening = next(
            (item for item in current_openings if item == request.opening), None
        )
        existing_allocations = self.allocations.list_all()
        proposed_pairs = {
            (item.sell_transaction_id, item.buy_transaction_id): item
            for item in request.allocations
        }
        existing_pairs = {
            (item.sell_transaction_id, item.buy_transaction_id): item
            for item in existing_allocations
            if (item.sell_transaction_id, item.buy_transaction_id) in proposed_pairs
        }
        if existing_pairs and existing_pairs != proposed_pairs:
            raise FifoRestatementError("Existing FIFO allocations differ")
        allocations_to_add = (
            () if existing_pairs == proposed_pairs else request.allocations
        )
        if matching_opening is None and allocations_to_add:
            raise FifoRestatementError("Legacy opening disappeared before restatement")
        proposed_openings = [
            item for item in current_openings if item != request.opening
        ]
        all_allocations = (
            existing_allocations
            if not allocations_to_add
            else [*existing_allocations, *allocations_to_add]
        )
        engine = TransactionEngine(
            corporate_actions=self.repos.corporate_actions.list_all(),
            lot_allocations=all_allocations,
            cost_pool_openings=proposed_openings,
        )
        ledger = engine.build_ledger(proposed_transactions)
        margin_pool = next(
            (
                pool
                for pool in ledger.cost_pools
                if pool.symbol == request.symbol
                and pool.market.value == request.market
                and pool.financing_type is FinancingType.MARGIN
            ),
            None,
        )
        if margin_pool is None:
            raise FifoRestatementError("Corrected margin pool is missing")
        expected_pool = (
            request.expected_margin_quantity,
            request.expected_margin_cost_basis,
            request.expected_margin_average_cost,
        )
        actual_pool = (
            margin_pool.quantity,
            margin_pool.cost_basis,
            margin_pool.average_cost,
        )
        if actual_pool != expected_pool:
            raise FifoRestatementError(f"Corrected margin pool mismatch: {actual_pool}")

        allocated_quantity: dict[str, Decimal] = {}
        allocated_fees: dict[str, Decimal] = {}
        for item in request.allocations:
            allocated_quantity[item.buy_transaction_id] = (
                allocated_quantity.get(item.buy_transaction_id, Decimal("0"))
                + item.matched_quantity
            )
            allocated_fees[item.buy_transaction_id] = (
                allocated_fees.get(item.buy_transaction_id, Decimal("0"))
                + item.allocated_buy_fee
            )
        corrected_by_id = {item.id: item for item in proposed_transactions}
        remaining_fees = sum(
            (
                item.fees - allocated_fees.get(item.id, Decimal("0"))
                for item in proposed_transactions
                if item.symbol == request.symbol
                and item.market.value == request.market
                and item.transaction_type is TransactionType.BUY
                and item.financing_type is FinancingType.MARGIN
                and item.quantity > allocated_quantity.get(item.id, Decimal("0"))
            ),
            Decimal("0"),
        )
        if remaining_fees != request.expected_remaining_buy_fees:
            raise FifoRestatementError(f"Remaining BUY fees mismatch: {remaining_fees}")

        sales = []
        realized_by_id = {item.transaction_id: item for item in ledger.realized_sales}
        for sell_id in sorted(
            {item.sell_transaction_id for item in request.allocations},
            key=lambda item: (
                corrected_by_id[item].trade_date,
                corrected_by_id[item].broker_order or "",
            ),
        ):
            sell = corrected_by_id[sell_id]
            realized = realized_by_id[sell_id]
            matches = tuple(
                item
                for item in request.allocations
                if item.sell_transaction_id == sell_id
            )
            sales.append(
                FifoSaleResult(
                    sell.id,
                    sell.broker_order,
                    sell.quantity,
                    realized.total_cost_basis,
                    realized.gross_proceeds,
                    realized.fees,
                    realized.taxes,
                    realized.realized_pnl,
                    matches,
                )
            )

        old_holding = next(
            (
                item
                for item in self.holdings.list_all()
                if item.symbol == request.symbol and item.market.value == request.market
            ),
            None,
        )
        position = next(
            item
            for item in ledger.positions
            if item.symbol == request.symbol and item.market.value == request.market
        )
        if old_holding is None or position.quantity != old_holding.quantity:
            raise FifoRestatementError("Aggregate holding quantity changed")
        new_holding = old_holding.model_copy(
            update={"average_cost": position.average_cost}
        )

        principal = self._principal_fingerprint(request)
        latest = self.daily.get_latest()
        if latest is None or latest.snapshot_date != request.expected_latest_snapshot:
            raise FifoRestatementError("Latest snapshot changed")
        affected = self.daily.list_between_dates(
            request.first_affected_date, request.expected_latest_snapshot
        )
        position_changes = []
        daily_changes = []
        changed_daily = {}
        for old_daily in affected:
            when = old_daily.snapshot_date
            old_rows = tuple(self.positions.list_by_date(when))
            target = next(
                (
                    item
                    for item in old_rows
                    if item.symbol == request.symbol
                    and item.market.value == request.market
                ),
                None,
            )
            if target is None:
                raise FifoRestatementError(f"Missing position snapshot for {when}")
            as_of = engine.build_ledger(
                [item for item in proposed_transactions if item.trade_date <= when],
                [
                    item
                    for item in self.repos.corporate_actions.list_all()
                    if item.effective_date <= when
                ],
            )
            current = next(
                item
                for item in as_of.positions
                if item.symbol == request.symbol and item.market.value == request.market
            )
            if current.quantity != target.quantity:
                raise FifoRestatementError(f"Snapshot quantity would change for {when}")
            cost_basis = current.cost_basis
            unrealized = target.market_value - cost_basis
            amended = target.model_copy(
                update={
                    "average_cost": current.average_cost,
                    "cost_basis": cost_basis,
                    "unrealized_pnl": unrealized,
                    "unrealized_return": (
                        unrealized / cost_basis if cost_basis else Decimal("0")
                    ),
                }
            )
            rows = tuple(
                amended if item.holding_id == target.holding_id else item
                for item in old_rows
            )
            total_cost = sum((item.cost_basis for item in rows), Decimal("0"))
            total_unrealized = sum((item.unrealized_pnl for item in rows), Decimal("0"))
            amended_daily = old_daily.model_copy(
                update={
                    "total_cost_basis": total_cost,
                    "total_unrealized_pnl": total_unrealized,
                }
            )
            position_changes.append((when, old_rows, rows))
            daily_changes.append((old_daily, amended_daily))
            changed_daily[when] = amended_daily

        annual_use_case = AnnualPnlUseCase(
            self.transactions,
            self.daily,
            self.annual,
            self.repos.dividend_events,
            self.repos.investment_cost_events,
            self.repos.fx_rates,
            transaction_engine=engine,
            corporate_actions=self.repos.corporate_actions,
        )
        annual_changes = []
        for old_annual in self.annual.list_between_dates(
            request.first_affected_date, request.expected_latest_snapshot
        ):
            valuation = changed_daily.get(old_annual.valuation_date)
            if valuation is None:
                valuation = self.daily.get_by_date(old_annual.valuation_date)
            if valuation is None:
                raise FifoRestatementError("Annual valuation snapshot is missing")
            calculated = annual_use_case.recalculate(
                old_annual.snapshot_date,
                unrealized_pnl=valuation.total_unrealized_pnl,
                valuation_date=old_annual.valuation_date,
                transactions_override=proposed_transactions,
            ).model_copy(update={"created_at": old_annual.created_at})
            annual_changes.append((old_annual, calculated))

        already_applied = (
            matching_opening is None
            and not transaction_changes
            and not allocations_to_add
            and old_holding == new_holding
            and all(before == after for before, after in daily_changes)
            and all(before == after for before, after in annual_changes)
        )
        sorted_transactions = sorted(
            transaction_changes,
            key=lambda pair: (
                pair[1].trade_date,
                pair[1].broker_order or "",
                pair[1].id,
            ),
        )
        sorted_allocations = sorted(
            allocations_to_add,
            key=lambda item: (item.sell_transaction_id, item.buy_transaction_id),
        )
        sorted_positions = sorted(position_changes, key=lambda item: item[0])
        sorted_daily = sorted(daily_changes, key=lambda pair: pair[0].snapshot_date)
        sorted_annual = sorted(annual_changes, key=lambda pair: pair[0].snapshot_date)

        def sorted_position_rows(rows: tuple[PositionSnapshot, ...]) -> list[object]:
            return sorted(
                rows,
                key=lambda item: (
                    item.market.value,
                    item.symbol,
                    item.holding_id,
                ),
            )

        canonical_payload = _canonical_json(
            {
                "transactions": [
                    {"before": before, "after": after}
                    for before, after in sorted_transactions
                ],
                "opening_delete": matching_opening,
                "allocations": sorted_allocations,
                "holding": {"before": old_holding, "after": new_holding},
                "positions": [
                    {
                        "snapshot_date": when,
                        "before": sorted_position_rows(before),
                        "after": sorted_position_rows(after),
                    }
                    for when, before, after in sorted_positions
                ],
                "daily": [
                    {"before": before, "after": after} for before, after in sorted_daily
                ],
                "annual": [
                    {"before": before, "after": after}
                    for before, after in sorted_annual
                ],
                "sales": sorted(
                    sales,
                    key=lambda item: item.transaction_id,
                ),
                "remaining_buy_fees": remaining_fees,
                "principal": principal,
                "audit_notes": request.audit_notes,
            }
        )
        return FifoRestatementPlan(
            sha256(canonical_payload.encode("utf-8")).hexdigest(),
            canonical_payload,
            tuple(transaction_changes),
            matching_opening,
            tuple(allocations_to_add),
            (old_holding, new_holding),
            tuple(position_changes),
            tuple(daily_changes),
            tuple(annual_changes),
            tuple(sales),
            remaining_fees,
            principal,
            request.audit_notes,
            already_applied,
        )

    def _principal_fingerprint(
        self, request: FifoRestatementRequest
    ) -> tuple[Decimal, Decimal, Decimal]:
        margin = self.repos.liabilities.get_by_id("liability-margin-financing")
        positions = {
            item.symbol: item
            for item in self.repos.margin_positions.list_by_liability(
                "liability-margin-financing"
            )
        }
        if (
            margin is None
            or request.symbol not in positions
            or "00406A" not in positions
        ):
            raise FifoRestatementError("Margin principal projections are missing")
        fingerprint = (
            margin.principal,
            positions[request.symbol].principal,
            positions["00406A"].principal,
        )
        expected = (
            request.expected_aggregate_principal,
            request.expected_symbol_principal,
            request.expected_other_principal,
        )
        if fingerprint != expected:
            raise FifoRestatementError(f"Principal state changed: {fingerprint}")
        return fingerprint
