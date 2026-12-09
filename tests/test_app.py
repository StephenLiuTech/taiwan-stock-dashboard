"""Smoke tests for the Streamlit application."""

import importlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

import app
from config import get_settings
from pams.application import DemoDataUseCase
from pams.dashboard import system_information

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_application_imports() -> None:
    """The application composition root imports without errors."""
    application = importlib.import_module("app")

    assert callable(application.main)


def test_streamlit_application_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Streamlit starts against isolated local data without external access."""
    for name in tuple(os.environ):
        if name.startswith("PAMS_"):
            monkeypatch.delenv(name)
    database_path = tmp_path / "dashboard.db"
    DemoDataUseCase(tmp_path / "production.db").execute(database_path)
    monkeypatch.setenv("PAMS_ENVIRONMENT", "test")
    monkeypatch.setenv("PAMS_DATABASE_URL", f"sqlite:///{database_path.as_posix()}")
    get_settings.cache_clear()
    monkeypatch.setattr(system_information, "current_commit", lambda _root: "a" * 40)
    checks = []

    def mock_check(repository: Path, current: str) -> system_information.UpdateCheck:
        checks.append((repository, current))
        return system_information.UpdateCheck("b" * 40, "Update available")

    monkeypatch.setattr(system_information, "check_updates", mock_check)
    system_information._cached_check.clear()

    try:
        application = AppTest.from_file(str(PROJECT_ROOT / "app.py")).run(timeout=10)

        assert not application.exception
        assert application.title[0].value == "PAMS"
        labels = {item.value for item in application.sidebar.text}
        assert {
            "Environment: DEV",
            "Current Git Commit: aaaaaaaa",
            "GitHub Latest main Commit: bbbbbbbb",
            "Update Status: Update available",
            "Database Backend: sqlite",
            "Database Schema Version: 17",
        } <= labels
        application.sidebar.checkbox[0].check().run()
        assert "Current Git Commit: " + "a" * 40 in {
            item.value for item in application.sidebar.text
        }
        assert len(checks) == 1
        application.sidebar.button[0].click().run()
        assert len(checks) == 2
        assert str(database_path) not in str(labels)
        year_input = next(
            item for item in application.number_input if item.label == "Ex-Date Year"
        )
        current_year = year_input.value
        year_input.set_value(current_year - 1).run()
        assert not application.exception
        assert (
            next(
                item
                for item in application.number_input
                if item.label == "Ex-Date Year"
            ).value
            == current_year - 1
        )
        monkeypatch.setenv("PAMS_ENVIRONMENT", "production")
        get_settings.cache_clear()
        application.run()
        assert "Environment: PRODUCTION" in {
            item.value for item in application.sidebar.text
        }
    finally:
        system_information._cached_check.clear()
        get_settings.cache_clear()


def test_entry_point_passes_current_application_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry point passes the composed valuation and analytics use cases."""
    valuation_use_case = object()
    analytics_use_case = object()
    received: list[tuple[object, object]] = []

    @contextmanager
    def fake_compose(_database: object) -> Iterator[SimpleNamespace]:
        yield SimpleNamespace(
            valuate_portfolio=valuation_use_case,
            analyze_portfolio=analytics_use_case,
            environment="test",
            database_backend="sqlite",
            database_schema_version=17,
            repositories=None,
        )

    monkeypatch.setattr(app, "compose_operations", fake_compose)
    monkeypatch.setattr(
        app,
        "render_dashboard",
        lambda valuation, analytics: received.append((valuation, analytics)),
    )
    monkeypatch.setattr(app.st, "set_page_config", lambda **_kwargs: None)

    monkeypatch.setattr(app, "render_system_information", lambda *_: None)
    app.main([])

    assert received == [(valuation_use_case, analytics_use_case)]
