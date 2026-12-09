"""Streamlit entry point for the PAMS portfolio dashboard."""

import argparse
import traceback
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import streamlit as st

from pams.application.report_sections import (
    BuildReportSectionsUseCase,
    ReportSectionSettings,
)
from pams.composition import compose_operations
from pams.dashboard import render_dashboard
from pams.dashboard.system_information import render_system_information


def parse_database_override(argv: Sequence[str] | None = None) -> Path | None:
    """Parse only dashboard-specific arguments forwarded by Streamlit."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--database", type=Path)
    arguments, _ = parser.parse_known_args(argv)
    return arguments.database


def main(argv: Sequence[str] | None = None) -> None:
    """Compose application use cases and render the dashboard."""
    st.set_page_config(page_title="PAMS", page_icon="📊", layout="wide")
    diagnostics = (None, None, None)
    try:
        with compose_operations(parse_database_override(argv)) as application:
            diagnostics = (
                application.environment,
                application.database_backend,
                application.database_schema_version,
            )
            assert application.valuate_portfolio is not None
            assert application.analyze_portfolio is not None
            render_dashboard(
                application.valuate_portfolio,
                application.analyze_portfolio,
            )
            if application.repositories is not None:
                repositories = application.repositories
                today = datetime.now(ZoneInfo("Asia/Taipei")).date()
                with st.expander("Dividend Calendar"):
                    year = st.number_input(
                        "Ex-Date Year",
                        min_value=1900,
                        max_value=today.year,
                        value=today.year,
                        step=1,
                    )
                    calendar = BuildReportSectionsUseCase(
                        repositories.holdings,
                        repositories.transactions,
                        repositories.dividend_events,
                        repositories.price_quotes,
                        repositories.watchlist,
                        ReportSectionSettings(),
                        corporate_actions=repositories.corporate_actions,
                        transaction_engine=application.transaction_engine,
                    ).dividend_calendar(today, int(year))
                    if calendar.items:
                        st.dataframe(
                            [
                                {
                                    "Ex-Date": item.ex_dividend_date.isoformat(),
                                    "Payment Date": str(item.payment_date or "N/A"),
                                    "Symbol": item.symbol,
                                    "Name": item.name,
                                    "Official Cash / Share": (
                                        str(item.dividend_per_share)
                                        if item.dividend_per_share is not None
                                        else "N/A"
                                    ),
                                    "Eligible Quantity": str(item.eligible_quantity),
                                    "Quantity Basis": (
                                        "Estimated"
                                        if item.quantity_is_estimated
                                        else "Historical"
                                    ),
                                    "Estimated Cash Dividend": (
                                        str(item.estimated_cash_dividend)
                                        if item.estimated_cash_dividend is not None
                                        else "N/A"
                                    ),
                                    "Calculated Cash Dividend": (
                                        str(item.calculated_cash_dividend)
                                        if item.calculated_cash_dividend is not None
                                        else "N/A"
                                    ),
                                    "Status": item.status,
                                }
                                for item in calendar.items
                            ],
                            hide_index=True,
                        )
                    else:
                        st.caption("No eligible dividend events for this year.")
    except Exception as error:
        st.title("PAMS")
        st.caption("Personal Asset Management System")
        st.exception(error)
        traceback.print_exc()
    render_system_information(Path(__file__).resolve().parent, *diagnostics)


if __name__ == "__main__":
    main()
