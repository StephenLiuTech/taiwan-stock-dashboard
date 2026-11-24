"""A multi-sale FIFO restatement is explicit, atomic, and idempotent."""

import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from database.schema import initialize_schema
from domain import (
    AnnualPnlSnapshot,
    Currency,
    DailySnapshot,
    FinancingType,
    Holding,
    HoldingType,
    Liability,
    LiabilityType,
    LotAllocation,
    MarginFinancingPosition,
    Market,
    PositionSnapshot,
    Transaction,
    TransactionCostPoolOpening,
    TransactionType,
)
from pams.application.fifo_restatement import (
    FifoRestatementError,
    FifoRestatementRequest,
    FifoRestatementUseCase,
    TransactionCorrection,
)
from repositories.provider import create_repositories
from services import TransactionEngine

D = Decimal
WHEN = date(2026, 10, 30)


def _transaction(
    transaction_id: str,
    transaction_type: TransactionType,
    quantity: str,
    price: str,
    *,
    financing: FinancingType | None = None,
    fee: str = "0",
) -> Transaction:
    return Transaction(
        id=transaction_id,
        symbol="TEST",
        market=Market.TWSE,
        transaction_type=transaction_type,
        trade_date=(
            date(2026, 1, 1) if transaction_type is TransactionType.BUY else WHEN
        ),
        settlement_date=(
            date(2026, 1, 1) if transaction_type is TransactionType.BUY else WHEN
        ),
        quantity=D(quantity),
        price=D(price),
        fees=D(fee),
        taxes=D("0"),
        currency=Currency.TWD,
        financing_type=financing,
        broker_order=transaction_id,
    )


def _fixture() -> tuple[sqlite3.Connection, object, FifoRestatementRequest]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    initialize_schema(connection)
    repos = create_repositories("sqlite", connection)
    cash = _transaction("cash-buy", TransactionType.BUY, "10", "10")
    margin = _transaction("margin-buy", TransactionType.BUY, "10", "20", fee="2")
    sell = _transaction(
        "margin-sell",
        TransactionType.SELL,
        "5",
        "30",
        financing=FinancingType.MARGIN,
    )
    for transaction in (cash, margin, sell):
        repos.transactions.add(transaction)
    opening = TransactionCostPoolOpening(
        "TEST",
        Market.TWSE,
        Currency.TWD,
        WHEN,
        D("10"),
        D("10"),
        "legacy migration opening",
        "test opening",
    )
    connection.execute(
        "INSERT INTO transaction_cost_pool_openings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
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
    old = (
        TransactionEngine(cost_pool_openings=[opening])
        .build_ledger([cash, margin, sell])
        .positions[0]
    )
    repos.holdings.upsert(
        Holding(
            id="holding-test",
            symbol="TEST",
            name="Test",
            market=Market.TWSE,
            currency=Currency.TWD,
            quantity=old.quantity,
            average_cost=old.average_cost,
            holding_type=HoldingType.STOCK,
        )
    )
    market_value = D("375")
    repos.position_snapshots.add_many(
        [
            PositionSnapshot(
                snapshot_date=WHEN,
                holding_id="holding-test",
                symbol="TEST",
                market=Market.TWSE,
                native_currency=Currency.TWD,
                quote_date=WHEN,
                quantity=old.quantity,
                average_cost=old.average_cost,
                close_price=D("25"),
                cost_basis=old.cost_basis,
                market_value=market_value,
                unrealized_pnl=market_value - old.cost_basis,
                unrealized_return=(market_value - old.cost_basis) / old.cost_basis,
                portfolio_weight=D("1"),
                daily_value_change=D("0"),
                daily_return=D("0"),
            )
        ]
    )
    repos.daily_snapshots.add(
        DailySnapshot(
            snapshot_date=WHEN,
            total_market_value=market_value,
            total_cost_basis=old.cost_basis,
            total_unrealized_pnl=market_value - old.cost_basis,
            total_liabilities=D("150"),
            net_asset_value=D("225"),
            leverage_ratio=D("0.4"),
            high_water_mark=D("225"),
            drawdown=D("0"),
        )
    )
    repos.annual_pnl_snapshots.add(
        AnnualPnlSnapshot(
            snapshot_date=WHEN,
            valuation_date=WHEN,
            year=2026,
            realized_pnl_ytd=D("75"),
            unrealized_pnl=market_value - old.cost_basis,
            dividend_income_ytd=D("0"),
            financing_cost_ytd=D("0"),
            other_cost_ytd=D("2"),
            total_pnl_ytd=D("223"),
        )
    )
    repos.liabilities.upsert(
        Liability(
            id="liability-margin-financing",
            liability_type=LiabilityType.MARGIN_FINANCING,
            principal=D("150"),
            currency=Currency.TWD,
        )
    )
    now = datetime(2026, 10, 30, tzinfo=UTC)
    for symbol, principal in (("TEST", "100"), ("00406A", "50")):
        repos.margin_positions.upsert(
            MarginFinancingPosition(
                id=f"margin-{symbol}",
                liability_id="liability-margin-financing",
                market=Market.TWSE,
                symbol=symbol,
                currency=Currency.TWD,
                principal=D(principal),
                financed_quantity=D("5"),
                created_at=now,
                updated_at=now,
            )
        )
    allocation = LotAllocation(
        sell_transaction_id="margin-sell",
        buy_transaction_id="margin-buy",
        matched_quantity=D("5"),
        matched_trade_cost=D("100"),
        allocated_buy_fee=D("1"),
        source="broker FIFO",
        source_reference="test",
        created_at=now,
    )
    request = FifoRestatementRequest(
        symbol="TEST",
        market="TWSE",
        opening=opening,
        transaction_corrections=(
            TransactionCorrection(
                "margin-buy", None, FinancingType.MARGIN, D("2"), D("2")
            ),
        ),
        allocations=(allocation,),
        first_affected_date=WHEN,
        expected_latest_snapshot=WHEN,
        expected_margin_quantity=D("5"),
        expected_margin_cost_basis=D("100"),
        expected_margin_average_cost=D("20"),
        expected_remaining_buy_fees=D("1"),
        expected_aggregate_principal=D("150"),
        expected_symbol_principal=D("100"),
        expected_other_principal=D("50"),
        audit_notes=(
            "CSV has no intraday timestamps",
            "same-day FIFO uses inferred reverse-chronological statement order",
        ),
    )
    return connection, repos, request


def test_fifo_preview_apply_and_repeat_are_idempotent() -> None:
    connection, repos, request = _fixture()
    use_case = FifoRestatementUseCase(connection, repos)
    plan = use_case.preview(request)
    assert len(plan.transactions) == 1
    assert len(plan.allocations) == 1
    assert plan.opening == request.opening
    assert plan.holding[1].quantity == D("15")
    assert plan.holding[1].average_cost == D("200") / D("15")
    assert plan.sales[0].matched_trade_cost == D("100")
    assert plan.sales[0].realized_pnl == D("50")
    assert plan.remaining_buy_fees == D("1")
    assert plan.daily[0][1].total_market_value == D("375")
    assert plan.daily[0][1].total_cost_basis == D("200")
    assert plan.principal_fingerprint == (D("150"), D("100"), D("50"))
    assert plan.audit_notes == request.audit_notes
    with pytest.raises(FifoRestatementError, match="changed"):
        use_case.apply(request, reviewed_fingerprint="bad")
    use_case.apply(request, reviewed_fingerprint=plan.fingerprint)
    repeat = use_case.preview(request)
    assert repeat.already_applied
    assert len(repos.lot_allocations.list_all()) == 1
    assert all(
        item.symbol != "TEST"
        for item in repos.transaction_cost_pool_openings.list_all()
    )
    connection.close()


def test_fifo_fingerprint_is_stable_and_excludes_volatile_metadata() -> None:
    connection, repos, request = _fixture()
    use_case = FifoRestatementUseCase(connection, repos)
    first = use_case.preview(request)
    second = use_case.preview(request)
    changed_time = request.allocations[0].model_copy(
        update={"created_at": request.allocations[0].created_at + timedelta(days=1)}
    )
    third = use_case.preview(replace(request, allocations=(changed_time,)))

    assert first.canonical_payload == second.canonical_payload
    assert second.canonical_payload == third.canonical_payload
    assert first.fingerprint == second.fingerprint == third.fingerprint
    assert '"created_at"' not in first.canonical_payload
    connection.close()


def test_fifo_apply_failure_rolls_back_opening_and_transactions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, repos, request = _fixture()
    use_case = FifoRestatementUseCase(connection, repos)
    plan = use_case.preview(request)

    def fail(_snapshot: AnnualPnlSnapshot) -> None:
        raise RuntimeError("annual write failed")

    monkeypatch.setattr(use_case.annual, "replace", fail)
    with pytest.raises(RuntimeError, match="annual write"):
        use_case.apply(request, reviewed_fingerprint=plan.fingerprint)
    assert repos.transactions.get_by_id("margin-buy").financing_type is None
    assert repos.lot_allocations.list_all() == []
    assert request.opening in repos.transaction_cost_pool_openings.list_all()
    connection.close()
