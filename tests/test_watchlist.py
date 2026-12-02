"""Watchlist repository, application, and CLI regression tests."""

# ruff: noqa: ANN001

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from database.schema import initialize_schema
from domain import Market, WatchlistItem
from pams.application import (
    DuplicateWatchlistItemError,
    WatchlistError,
    WatchlistItemNotFoundError,
    WatchlistUseCase,
)
from pams.cli import ExitCode, main
from repositories import SQLitePriceQuoteRepository, SQLiteWatchlistRepository


def test_watchlist_repository_add_list_show_remove(connection) -> None:
    initialize_schema(connection)
    repository = SQLiteWatchlistRepository(connection)
    item = WatchlistItem(
        symbol="2330",
        market=Market.TWSE,
        display_name="TSMC",
        target_price=Decimal("1200.5"),
    )
    repository.add(item)
    assert repository.list_all() == [item]
    assert repository.get("2330") == item
    assert repository.remove("2330") is True
    assert repository.remove("2330") is False


def test_watchlist_use_case_duplicate_missing_and_missing_quote(connection) -> None:
    initialize_schema(connection)
    use_case = WatchlistUseCase(
        SQLiteWatchlistRepository(connection), SQLitePriceQuoteRepository(connection)
    )
    result = use_case.add("2330", "TWSE", target_price=Decimal("1000"))
    assert result.latest_price is None
    try:
        use_case.add("2330", "TWSE")
    except DuplicateWatchlistItemError:
        pass
    else:
        raise AssertionError("duplicate watchlist entry was accepted")
    use_case.remove("2330")
    try:
        use_case.show("2330")
    except WatchlistItemNotFoundError:
        pass
    else:
        raise AssertionError("missing watchlist entry was returned")
    try:
        use_case.add("2330", "NYSE")
    except WatchlistError:
        pass
    else:
        raise AssertionError("unsupported watchlist market was accepted")


def test_watchlist_cli_round_trip(tmp_path: Path, capsys) -> None:
    database = tmp_path / "watchlist.db"
    common = ["--database", str(database)]
    assert main(["db", "init", *common]) == 0
    assert main(["watchlist", "add", "2330", "--market", "TWSE", *common]) == 0
    assert main(["watchlist", "list", *common]) == 0
    assert "2330 | TWSE" in capsys.readouterr().out
    assert (
        main(["watchlist", "update", "2330", "--target-price", "1200.125", *common])
        == 0
    )
    assert "1200.125" in capsys.readouterr().out
    assert main(["watchlist", "show", "2330", *common]) == 0
    assert main(["watchlist", "remove", "2330", *common]) == 0
    assert main(["watchlist", "show", "2330", *common]) == ExitCode.SECURITY_ERROR


def test_watchlist_update_targets_only_requested_fields(connection) -> None:
    initialize_schema(connection)
    repository = SQLiteWatchlistRepository(connection)
    use_case = WatchlistUseCase(repository, SQLitePriceQuoteRepository(connection))
    use_case.add("2330", "TWSE", display_name="Original", notes="keep")
    connection.execute("CREATE TABLE watchlist_update_log (column_name text)")
    connection.execute(
        """CREATE TRIGGER watchlist_notes_probe AFTER UPDATE OF notes ON watchlist
        BEGIN INSERT INTO watchlist_update_log VALUES ('notes'); END"""
    )
    connection.execute(
        """CREATE TRIGGER watchlist_name_probe AFTER UPDATE OF display_name ON watchlist
        BEGIN INSERT INTO watchlist_update_log VALUES ('display_name'); END"""
    )
    connection.execute(
        """CREATE TRIGGER watchlist_update_probe AFTER UPDATE ON watchlist
        BEGIN INSERT INTO watchlist_update_log VALUES ('any'); END"""
    )
    result = use_case.update("2330", target_price=Decimal("0"), notes=None)
    assert result.target_price == 0 and result.notes == "keep"
    assert [
        row[0]
        for row in connection.execute("SELECT column_name FROM watchlist_update_log")
    ] == ["any"]
    result = use_case.update("2330", notes="", buy_below_price=Decimal("1.125"))
    assert (result.notes, result.buy_below_price, result.display_name) == (
        "",
        Decimal("1.125"),
        "Original",
    )
    with pytest.raises(WatchlistError, match="at least one"):
        use_case.update("2330")
    with pytest.raises(WatchlistItemNotFoundError):
        use_case.update("0050", notes="missing")
    with pytest.raises(ValidationError):
        use_case.update("2330", target_price=False)
    with pytest.raises(TypeError):
        use_case.update("2330", **{"market": "US"})
    assert (
        repository.update(WatchlistItem(symbol="2330", market=Market.TWSE)).notes == ""
    )
    assert sorted(
        row[0]
        for row in connection.execute("SELECT column_name FROM watchlist_update_log")
    ) == ["any", "any", "notes"]
