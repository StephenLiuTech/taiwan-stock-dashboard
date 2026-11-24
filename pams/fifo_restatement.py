"""Guarded production preview/apply CLI for a multi-sale FIFO restatement."""

import argparse
import json
import sqlite3
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from config import get_settings
from database.provider import open_database
from database.schema import SCHEMA_VERSION, initialize_schema
from domain import (
    Currency,
    FinancingType,
    LotAllocation,
    Market,
    TransactionCostPoolOpening,
)
from pams.application.fifo_restatement import (
    FifoRestatementRequest,
    FifoRestatementUseCase,
    TransactionCorrection,
)
from pams.lot_restatement import _verified_backup
from repositories.provider import create_repositories


def _financing(value: str | None) -> FinancingType | None:
    return FinancingType(value) if value else None


def _request(path: Path) -> FifoRestatementRequest:
    raw = json.loads(path.read_text(encoding="utf-8"))
    opening = raw["opening"]
    return FifoRestatementRequest(
        symbol=raw["symbol"],
        market=raw["market"],
        opening=TransactionCostPoolOpening(
            symbol=raw["symbol"],
            market=Market(raw["market"]),
            currency=Currency(raw["currency"]),
            effective_date=date.fromisoformat(opening["effective_date"]),
            cash_quantity=Decimal(str(opening["cash_quantity"])),
            margin_quantity=Decimal(str(opening["margin_quantity"])),
            source=opening["source"],
            source_reference=opening["source_reference"],
        ),
        transaction_corrections=tuple(
            TransactionCorrection(
                item["transaction_id"],
                _financing(item["expected_financing_type"]),
                _financing(item["corrected_financing_type"]),
                Decimal(str(item["expected_fee"])),
                Decimal(str(item["corrected_fee"])),
            )
            for item in raw["transaction_corrections"]
        ),
        allocations=tuple(
            LotAllocation(
                sell_transaction_id=item["sell_transaction_id"],
                buy_transaction_id=item["buy_transaction_id"],
                matched_quantity=Decimal(str(item["matched_quantity"])),
                matched_trade_cost=Decimal(str(item["matched_trade_cost"])),
                allocated_buy_fee=Decimal(str(item["allocated_buy_fee"])),
                source=item["source"],
                source_reference=item["source_reference"],
                created_at=datetime.fromisoformat(item["created_at"]),
            )
            for item in raw["allocations"]
        ),
        first_affected_date=date.fromisoformat(raw["first_affected_date"]),
        expected_latest_snapshot=date.fromisoformat(raw["expected_latest_snapshot"]),
        expected_margin_quantity=Decimal(str(raw["expected_margin_quantity"])),
        expected_margin_cost_basis=Decimal(str(raw["expected_margin_cost_basis"])),
        expected_margin_average_cost=Decimal(str(raw["expected_margin_average_cost"])),
        expected_remaining_buy_fees=Decimal(str(raw["expected_remaining_buy_fees"])),
        expected_aggregate_principal=Decimal(str(raw["expected_aggregate_principal"])),
        expected_symbol_principal=Decimal(str(raw["expected_symbol_principal"])),
        expected_other_principal=Decimal(str(raw["expected_other_principal"])),
        audit_notes=tuple(raw.get("audit_notes", ())),
    )


def _clone(production: object) -> sqlite3.Connection:
    local = sqlite3.connect(":memory:")
    local.row_factory = sqlite3.Row
    initialize_schema(local)
    local.execute("PRAGMA foreign_keys=OFF")
    tables = [
        row[0]
        for row in local.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name != 'schema_version'"
        ).fetchall()
    ]
    for table in tables:
        local.execute(f"DELETE FROM {table}")
    available = {
        row[0]
        for row in production.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' AND table_type='BASE TABLE'"
        ).fetchall()
    }
    for table in tables:
        if table not in available:
            continue
        columns = [
            row[1] for row in local.execute(f"PRAGMA table_info({table})").fetchall()
        ]
        remote = {
            row[0]
            for row in production.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name=?",
                (table,),
            ).fetchall()
        }
        columns = [name for name in columns if name in remote]
        if not columns:
            continue
        names = ", ".join(columns)
        placeholders = ", ".join("?" for _ in columns)
        rows = production.execute(f"SELECT {names} FROM {table}").fetchall()
        local.executemany(
            f"INSERT INTO {table} ({names}) VALUES ({placeholders})",
            [
                tuple(
                    value.isoformat() if isinstance(value, datetime) else value
                    for value in (row[name] for name in columns)
                )
                for row in rows
            ],
        )
    local.commit()
    local.execute("PRAGMA foreign_keys=ON")
    return local


def _view(value: object) -> dict:
    return value.model_dump(mode="json")


def _summary(plan: object) -> dict:
    return {
        "fingerprint": plan.fingerprint,
        "canonical_payload": json.loads(plan.canonical_payload),
        "already_applied": plan.already_applied,
        "counts": {
            "transaction_updates": len(plan.transactions),
            "opening_deletes": int(plan.opening is not None),
            "allocation_inserts": len(plan.allocations),
            "holding_updates": int(plan.holding[0] != plan.holding[1]),
            "position_snapshot_dates": len(plan.positions),
            "daily_snapshots": len(plan.daily),
            "annual_snapshots": len(plan.annual),
            "principal_updates": 0,
        },
        "transaction_updates": [
            {"before": _view(before), "after": _view(after)}
            for before, after in plan.transactions
        ],
        "opening_delete": (
            {
                "symbol": plan.opening.symbol,
                "market": plan.opening.market.value,
                "currency": plan.opening.currency.value,
                "effective_date": plan.opening.effective_date.isoformat(),
                "cash_quantity": str(plan.opening.cash_quantity),
                "margin_quantity": str(plan.opening.margin_quantity),
                "source": plan.opening.source,
                "source_reference": plan.opening.source_reference,
            }
            if plan.opening
            else None
        ),
        "allocation_inserts": [_view(item) for item in plan.allocations],
        "sales": [
            {
                "transaction_id": item.transaction_id,
                "broker_order": item.broker_order,
                "quantity": str(item.quantity),
                "matched_trade_cost": str(item.matched_trade_cost),
                "gross_proceeds": str(item.gross_proceeds),
                "sell_fee": str(item.sell_fee),
                "tax": str(item.tax),
                "realized_pnl": str(item.realized_pnl),
                "matches": [
                    {
                        "buy_transaction_id": match.buy_transaction_id,
                        "quantity": str(match.matched_quantity),
                        "trade_cost": str(match.matched_trade_cost),
                        "allocated_buy_fee": str(match.allocated_buy_fee),
                        "source_reference": match.source_reference,
                    }
                    for match in item.allocations
                ],
            }
            for item in plan.sales
        ],
        "holding": {
            "before": _view(plan.holding[0]),
            "after": _view(plan.holding[1]),
        },
        "remaining_allocated_buy_fees": str(plan.remaining_buy_fees),
        "principal_fingerprint": {
            "aggregate": str(plan.principal_fingerprint[0]),
            "2027": str(plan.principal_fingerprint[1]),
            "00406A": str(plan.principal_fingerprint[2]),
        },
        "audit_notes": list(plan.audit_notes),
        "position_updates": [
            {
                "date": when.isoformat(),
                "before_2027": next(
                    _view(item) for item in before if item.symbol == "2027"
                ),
                "after_2027": next(
                    _view(item) for item in after if item.symbol == "2027"
                ),
            }
            for when, before, after in plan.positions
        ],
        "daily_updates": [
            {"before": _view(before), "after": _view(after)}
            for before, after in plan.daily
        ],
        "annual_updates": [
            {"before": _view(before), "after": _view(after)}
            for before, after in plan.annual
        ],
        "rollback_scope": {
            "transaction_restore": [_view(before) for before, _ in plan.transactions],
            "opening_restore": "opening_delete",
            "allocation_delete_pairs": [
                [item.sell_transaction_id, item.buy_transaction_id]
                for item in plan.allocations
            ],
            "holding_restore": _view(plan.holding[0]),
            "position_restore_dates": [
                when.isoformat() for when, _, _ in plan.positions
            ],
            "daily_restore_dates": [
                before.snapshot_date.isoformat() for before, _ in plan.daily
            ],
            "annual_restore_dates": [
                before.snapshot_date.isoformat() for before, _ in plan.annual
            ],
            "principal_ledger": "assert unchanged",
            "atomicity": "single database transaction",
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pams.fifo_restatement")
    parser.add_argument("--manifest", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--reviewed-fingerprint")
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--backup-sha256")
    args = parser.parse_args(argv)
    if args.apply and not (
        args.reviewed_fingerprint and args.backup and args.backup_sha256
    ):
        parser.error("--apply requires fingerprint and verified backup")
    request = _request(args.manifest)
    setting = get_settings().database_url
    url = (
        setting.get_secret_value()
        if hasattr(setting, "get_secret_value")
        else str(setting)
    )
    target = open_database(url)
    try:
        if target.backend != "postgresql":
            raise ValueError("Controlled restatement requires PostgreSQL")
        if args.dry_run:
            target.connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
            version = target.connection.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()[0]
            if version != SCHEMA_VERSION:
                raise ValueError("Unexpected production schema version")
            local = _clone(target.connection)
            target.connection.rollback()
            try:
                repositories = create_repositories("sqlite", local)
                plan = FifoRestatementUseCase(local, repositories).preview(request)
            finally:
                local.close()
        else:
            _verified_backup(args.backup, args.backup_sha256)
            target.connection.rollback()
            repositories = create_repositories("postgresql", target.connection)
            plan = FifoRestatementUseCase(target.connection, repositories).apply(
                request, reviewed_fingerprint=args.reviewed_fingerprint
            )
        print(json.dumps(_summary(plan), ensure_ascii=True, indent=2))
        return 0
    finally:
        target.connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
