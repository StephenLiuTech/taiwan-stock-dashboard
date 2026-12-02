"""Focused, read-only deployment checks for the PAMS financial schema."""

import re
from dataclasses import dataclass
from typing import Literal

from database.provider import DatabaseAccessError, DatabaseHandle

# Critical column subset. Read/write grants below cover the complete runtime table set.
COLUMNS = {
    "schema_version": {"version": "integer", "applied_at": "text"},
    "holdings": {
        "id": "text",
        "symbol": "text",
        "market": "text",
        "quantity": "text",
        "average_cost": "text",
    },
    "transactions": {
        "id": "text",
        "symbol": "text",
        "market": "text",
        "trade_date": "text",
        "quantity": "text",
        "price": "text",
        "gross_amount": "text",
        "fees": "text",
        "taxes": "text",
        "financing_type": "text",
        "broker_order": "text",
    },
    "margin_financing_positions": {
        "id": "text",
        "liability_id": "text",
        "market": "text",
        "symbol": "text",
        "principal": "text",
        "financed_quantity": "text",
    },
    "liabilities": {"id": "text", "liability_type": "text", "principal": "text"},
    "liability_principal_events": {
        "liability_id": "text",
        "effective_date": "text",
        "sequence": "integer",
        "principal_delta": "text",
        "margin_position_id": "text",
    },
    "lot_allocations": {
        "buy_transaction_id": "text",
        "sell_transaction_id": "text",
        "matched_quantity": "text",
    },
    "investment_cost_events": {"id": "text", "event_date": "text", "amount": "text"},
    "price_quotes": {
        "symbol": "text",
        "market": "text",
        "trade_date": "text",
        "close_price": "text",
    },
    "fx_rates": {
        "base_currency": "text",
        "quote_currency": "text",
        "rate_date": "text",
        "rate": "text",
        "source": "text",
    },
    "daily_snapshots": {
        "snapshot_date": "text",
        "total_market_value": "text",
        "total_cost_basis": "text",
        "total_unrealized_pnl": "text",
        "net_asset_value": "text",
    },
    "position_snapshots": {
        "snapshot_date": "text",
        "holding_id": "text",
        "quantity": "text",
        "cost_basis": "text",
        "market_value": "text",
        "unrealized_pnl": "text",
    },
    "annual_pnl_snapshots": {
        "snapshot_date": "text",
        "valuation_date": "text",
        "total_pnl_ytd": "text",
        "unrealized_pnl": "text",
    },
    "report_deliveries": {
        "id": "text",
        "report_type": "text",
        "report_date": "text",
        "recipient": "text",
        "status": "text",
        "sent_at": "text",
    },
}

PRIMARY = {
    "schema_version": ("version",),
    "transactions": ("id",),
    "holdings": ("id",),
    "lot_allocations": ("sell_transaction_id", "buy_transaction_id"),
    "daily_snapshots": ("snapshot_date",),
    "position_snapshots": ("snapshot_date", "holding_id"),
    "annual_pnl_snapshots": ("snapshot_date",),
    "report_deliveries": ("id",),
    "price_quotes": ("symbol", "market", "trade_date"),
    "fx_rates": ("base_currency", "quote_currency", "rate_date", "source"),
}

UNIQUE = {
    "holdings": ("symbol", "market"),
    "margin_financing_positions": ("liability_id", "market", "symbol"),
    "report_deliveries": ("report_type", "report_date", "recipient"),
    "liability_principal_events": ("liability_id", "effective_date", "sequence"),
}

FOREIGN = {
    "position_snapshots": (("holding_id", "holdings", "id"),),
    "lot_allocations": (
        ("sell_transaction_id", "transactions", "id"),
        ("buy_transaction_id", "transactions", "id"),
    ),
    "margin_financing_positions": (("liability_id", "liabilities", "id"),),
}

LEDGER_READS = {
    "schema_version",
    "holdings",
    "transactions",
    "liabilities",
    "corporate_actions",
    "lot_allocations",
    "transaction_cost_pool_openings",
    "liability_principal_events",
    "margin_financing_positions",
    "investment_cost_events",
    "price_quotes",
    "fx_rates",
    "daily_snapshots",
    "position_snapshots",
    "annual_pnl_snapshots",
    "dividend_events",
}
DASHBOARD = dict.fromkeys(LEDGER_READS, "SELECT") | {
    "holdings": "SELECT INSERT UPDATE",
    "transactions": "SELECT INSERT",
    "liabilities": "SELECT INSERT UPDATE",
    "liability_principal_events": "SELECT INSERT",
    "margin_financing_positions": "SELECT INSERT UPDATE",
    "investment_cost_events": "SELECT INSERT",
    "corporate_actions": "SELECT INSERT",
    "watchlist": "SELECT INSERT UPDATE DELETE",
}
DAILY_REPORT = dict.fromkeys(
    LEDGER_READS | {"watchlist", "stock_net_equity_history"}, "SELECT"
) | {
    "holdings": "SELECT INSERT UPDATE",
    "price_quotes": "SELECT INSERT UPDATE DELETE",
    "fx_rates": "SELECT INSERT UPDATE",
    "daily_snapshots": "SELECT INSERT DELETE",
    "position_snapshots": "SELECT INSERT DELETE",
    "annual_pnl_snapshots": "SELECT INSERT",
    "investment_cost_events": "SELECT INSERT",
    "dividend_events": "SELECT INSERT UPDATE",
    "report_deliveries": "SELECT INSERT UPDATE",
}
CHECKER = dict.fromkeys(
    (
        "schema_version",
        "transactions",
        "holdings",
        "margin_financing_positions",
        "liabilities",
        "daily_snapshots",
        "position_snapshots",
        "annual_pnl_snapshots",
        "report_deliveries",
    ),
    "SELECT",
)
ALL_TABLES = (
    set(COLUMNS)
    | set(DASHBOARD)
    | set(DAILY_REPORT)
    | {"dividends", "broker_import_records"}
)


@dataclass(frozen=True)
class RuntimeRoles:
    dashboard: str
    daily_report: str
    migration: str
    rls_mode: Literal["disabled", "enabled", "forced"] = "enabled"


def _normalized(sql: str) -> str:
    return re.sub(r'[\s"\x27]+', "", sql.lower())


def _metadata(handle: DatabaseHandle) -> tuple[dict, dict, dict, dict, dict]:
    conn = handle.connection
    cols: dict = {}
    primary: dict = {}
    unique: dict = {}
    foreign: dict = {}
    definitions: dict = {}
    if handle.backend == "sqlite":
        for table, ddl in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
        ):
            if table not in ALL_TABLES:
                continue
            definitions[table] = ddl or ""
            info = conn.execute(
                "SELECT name, type, pk FROM pragma_table_info(?)", (table,)
            ).fetchall()
            cols[table] = {r[0]: r[1].lower() for r in info}
            primary[table] = tuple(
                r[0] for r in sorted(info, key=lambda row: row[2]) if r[2]
            )
            foreign[table] = {
                (r[0], r[1], r[2])
                for r in conn.execute(
                    'SELECT "from", "table", "to" FROM pragma_foreign_key_list(?)',
                    (table,),
                )
            }
            unique[table] = set()
            for index, partial in conn.execute(
                'SELECT name, partial FROM pragma_index_list(?) WHERE "unique" = 1',
                (table,),
            ):
                if not partial:
                    unique[table].add(
                        tuple(
                            r[0]
                            for r in conn.execute(
                                "SELECT name FROM pragma_index_info(?) ORDER BY seqno",
                                (index,),
                            )
                        )
                    )
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='ux_transactions_broker_order' AND tbl_name='transactions'"
        ).fetchone()
        definitions["broker_index"] = row[0] if row else ""
    else:
        for row in conn.execute(
            """
            SELECT c.relname, a.attname, pg_catalog.format_type(a.atttypid,a.atttypmod)
            FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
            WHERE n.nspname=current_schema() AND c.relkind IN ('r','p')
              AND a.attnum>0 AND NOT a.attisdropped
        """
        ).fetchall():
            cols.setdefault(row[0], {})[row[1]] = row[2]
        for row in conn.execute(
            """
            SELECT c.relname, x.contype, pg_catalog.pg_get_constraintdef(x.oid)
            FROM pg_catalog.pg_constraint x JOIN pg_catalog.pg_class c ON c.oid=x.conrelid
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=current_schema()
        """
        ).fetchall():
            table, kind, definition = row[0], row[1], row[2]
            if kind == "p":
                primary[table] = tuple(
                    _normalized(definition).split("(", 1)[1].split(")", 1)[0].split(",")
                )
            elif kind == "f":
                match = re.match(
                    r"foreignkey\((\w+)\)references(?:\w+\.)?(\w+)\((\w+)\)",
                    _normalized(definition),
                )
                if match:
                    foreign.setdefault(table, set()).add(match.groups())
            elif kind == "c":
                definitions[table] = definitions.get(table, "") + definition
        for row in conn.execute(
            """
            SELECT tablename,indexname,indexdef FROM pg_catalog.pg_indexes
            WHERE schemaname=current_schema()
        """
        ).fetchall():
            text = _normalized(row[2])
            match = re.search(r"usingbtree\(([\w,]+)\)$", text)
            if text.startswith("createuniqueindex") and match:
                unique.setdefault(row[0], set()).add(tuple(match[1].split(",")))
            if row[1] == "ux_transactions_broker_order" and row[0] == "transactions":
                definitions["broker_index"] = row[2]
    return cols, primary, unique, foreign, definitions


def _rls_issues(handle: DatabaseHandle, roles: RuntimeRoles, checker: str) -> list[str]:
    conn = handle.connection
    issues = []
    enabled = roles.rls_mode != "disabled"
    forced = roles.rls_mode == "forced"
    for row in conn.execute(
        """SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
           FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
             ON n.oid = c.relnamespace
           WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p')
           ORDER BY c.relname"""
    ).fetchall():
        table, actual_enabled, actual_forced = row[0], row[1], row[2]
        if table in ALL_TABLES and (actual_enabled, actual_forced) != (enabled, forced):
            issues.append(
                f"{table}: RLS state {actual_enabled=}, {actual_forced=}; "
                f"expected {roles.rls_mode}"
            )
    if not enabled:
        return issues
    policies = conn.execute(
        """SELECT tablename, cmd, roles::text[], permissive, qual, with_check
           FROM pg_catalog.pg_policies WHERE schemaname = current_schema()
           ORDER BY tablename, policyname"""
    ).fetchall()
    for role, grants in (
        (roles.dashboard, DASHBOARD),
        (roles.daily_report, DAILY_REPORT),
        (checker, CHECKER),
    ):
        expected = {(table, op) for table, ops in grants.items() for op in ops.split()}
        configured = set()
        for row in policies:
            table, op, targets, kind, using, check = (row[i] for i in range(6))
            if table not in ALL_TABLES or (
                role not in targets and "public" not in targets
            ):
                continue
            if targets != [role] or (table, op) not in expected or kind != "PERMISSIVE":
                issues.append(f"{role}: unexpected RLS policy for {op} on {table}")
                continue
            if (table, op) in configured:
                issues.append(f"{role}: duplicate RLS {op} policy on {table}")
                continue
            if (op != "INSERT" and using is None) or (
                op in {"INSERT", "UPDATE"} and check is None
            ):
                issues.append(f"{role}: incomplete RLS expression for {op} on {table}")
                continue
            configured.add((table, op))
        for table, op in sorted(expected - configured):
            issues.append(f"{role}: missing RLS {op} policy on {table}")
    return issues


def _role_issues(handle: DatabaseHandle, roles: RuntimeRoles) -> list[str]:
    conn = handle.connection
    issues = []
    checker = conn.execute("SELECT current_user").fetchone()[0]
    if len({roles.dashboard, roles.daily_report, roles.migration, checker}) != 4:
        return [
            "Schema Checker, Dashboard, Daily Report and migration roles must be distinct"
        ]
    for role, grants in (
        (roles.dashboard, DASHBOARD),
        (roles.daily_report, DAILY_REPORT),
        (checker, CHECKER),
    ):
        row = conn.execute(
            """
            SELECT r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls,
                   has_database_privilege(r.oid, current_database(), 'CONNECT'),
                   has_schema_privilege(r.oid, current_schema(), 'USAGE'),
                   has_database_privilege(r.oid, current_database(), 'CREATE,TEMP'),
                   has_schema_privilege(r.oid, current_schema(), 'CREATE')
                      OR has_schema_privilege(r.oid, current_schema(), 'USAGE WITH GRANT OPTION')
                      OR has_database_privilege(r.oid, current_database(), 'CONNECT WITH GRANT OPTION'),
                   EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid),
                   EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
                           ON n.oid=c.relnamespace WHERE n.nspname = current_schema() AND c.relowner = r.oid),
                   EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n WHERE n.nspname=current_schema() AND n.nspowner=r.oid),
                   EXISTS (SELECT 1 FROM pg_catalog.pg_database d WHERE d.datname=current_database() AND d.datdba=r.oid)
            FROM pg_catalog.pg_roles r WHERE r.rolname=?
        """,
            (role,),
        ).fetchone()
        if row is None:
            issues.append(f"Missing runtime role: {role}")
            continue
        if not row[1] or not row[2]:
            issues.append(f"{role}: requires database CONNECT and schema USAGE")
        if row[0] or any(row[i] for i in range(3, 9)):
            issues.append(
                f"{role}: elevated attributes, ownership, membership or CREATE/TEMP privilege"
            )
        for row in conn.execute(
            """
            SELECT c.relname, p.priv,
                   CASE WHEN p.priv='MAINTAIN' AND current_setting('server_version_num')::int < 170000
                        THEN false ELSE has_table_privilege(?,c.oid,p.priv) END,
                   CASE WHEN p.priv='MAINTAIN' AND current_setting('server_version_num')::int < 170000
                        THEN false ELSE has_table_privilege(?,c.oid,p.priv || ' WITH GRANT OPTION') END
            FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN']) p(priv)
            WHERE n.nspname=current_schema() AND c.relkind IN ('r','p')
        """,
            (role, role),
        ).fetchall():
            table, privilege, allowed = row[0], row[1], row[2]
            if table in ALL_TABLES:
                expected = privilege in grants.get(table, "").split()
                if row[3]:
                    issues.append(
                        f"{role}: unexpected {privilege} grant option on {table}"
                    )
                if expected != allowed:
                    issues.append(
                        f"{role}: {'missing' if expected else 'unexpected'} {privilege} on {table}"
                    )
        for row in conn.execute(
            """
            SELECT c.relname, a.attname, p.priv,
                   has_column_privilege(?, c.oid, a.attnum, p.priv || ' WITH GRANT OPTION')
            FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES']) p(priv)
            WHERE n.nspname=current_schema() AND c.relkind IN ('r','p')
              AND a.attnum>0 AND NOT a.attisdropped
              AND (has_column_privilege(?,c.oid,a.attnum,p.priv)
                   AND NOT has_table_privilege(?,c.oid,p.priv)
                OR has_column_privilege(?,c.oid,a.attnum,p.priv || ' WITH GRANT OPTION'))
            """,
            (role, role, role, role),
        ).fetchall():
            if row[0] in ALL_TABLES:
                issues.append(
                    f"{role}: unexpected column grant{' option' if row[3] else ''} "
                    f"{row[2]} on {row[0]}.{row[1]}"
                )
        if conn.execute(
            """
            SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=current_schema() AND c.relkind='S'
              AND CASE WHEN c.relkind='S' THEN has_sequence_privilege(?,c.oid,'USAGE,SELECT,UPDATE') ELSE false END)
        """,
            (role,),
        ).fetchone()[0]:
            issues.append(f"{role}: unexpected sequence privileges")
    if not conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=?)",
        (roles.migration,),
    ).fetchone()[0]:
        issues.append(f"Missing migration role: {roles.migration}")
    return issues + _rls_issues(handle, roles, checker)


def validate_deployment(
    handle: DatabaseHandle, roles: RuntimeRoles | None = None
) -> int:
    """Require the critical schema and PostgreSQL runtime privileges without writes."""
    version = handle.validate_schema()
    cols, primary, unique, foreign, definitions = _metadata(handle)
    issues = []
    for table in sorted(ALL_TABLES):
        if table not in cols:
            issues.append(f"Missing table: {table}")
        for column, kind in COLUMNS.get(table, {}).items():
            if cols.get(table, {}).get(column) != kind:
                issues.append(
                    f"Missing or incompatible column: {table}.{column} (expected {kind})"
                )
    for table, keys in PRIMARY.items():
        if primary.get(table) != keys:
            issues.append(f"Missing primary key: {table} {keys}")
    for table, keys in UNIQUE.items():
        if keys not in unique.get(table, set()):
            issues.append(f"Missing unique constraint: {table} {keys}")
    for table, keys in FOREIGN.items():
        if not set(keys) <= foreign.get(table, set()):
            issues.append(f"Missing foreign key: {table}")
    broker = _normalized(definitions.get("broker_index", ""))
    if not (
        broker.startswith("createuniqueindex")
        and "(market,trade_date,broker_order)" in broker
        and "where" in broker
        and broker.split("where", 1)[1].strip("()") == "broker_orderisnotnull"
    ):
        issues.append("Missing partial unique broker order index")
    status = _normalized(definitions.get("report_deliveries", ""))
    # SQLite keeps the IN expression; PostgreSQL canonicalizes it to ANY/ARRAY.
    if not (
        "statusin(sending,sent,failed)" in status
        or "status=any(array[sending::text,sent::text,failed::text])" in status
    ):
        issues.append("Missing report delivery status constraint")
    if handle.backend == "postgresql":
        if roles is None:
            issues.append(
                "PostgreSQL preflight requires Dashboard, Daily Report and migration roles"
            )
        else:
            issues.extend(_role_issues(handle, roles))
    elif roles is not None:
        issues.append("PostgreSQL role names do not apply to SQLite")
    if issues:
        raise DatabaseAccessError("schema_preflight_failed", "\n".join(issues))
    return version
