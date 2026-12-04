"""Backup retention and operator-safety tests using synthetic files."""

import json
import os
import subprocess
from datetime import date, datetime
from pathlib import Path

import pytest

from scripts import database_backup as backup


def archive(root: Path, year: int, month: int, day: int) -> Path:
    at = datetime(year, month, day, 18, tzinfo=backup.TAIPEI)
    path = root / at.strftime("pams-%Y%m%dT%H%M%S.%f%z")
    path.mkdir(mode=0o700)
    (path / backup.ARCHIVE).write_bytes(b"synthetic archive")
    (path / backup.METADATA).write_text("{}", encoding="ascii")
    (path / backup.MANIFEST).write_text(
        json.dumps(
            {
                "format": 1,
                "verification_result": "PASS",
                "backup_time": at.isoformat(),
                "file_size": (path / backup.ARCHIVE).stat().st_size,
                "sha256": backup.digest(path / backup.ARCHIVE),
                "catalog_sha256": backup.digest(path / backup.METADATA),
            }
        ),
        encoding="utf-8",
    )
    for file in path.iterdir():
        file.chmod(0o600)
    return path


@pytest.mark.skipif(os.name == "nt", reason="macOS backup store uses POSIX file modes")
def test_retention_keeps_daily_monthly_and_unmanaged_backups(tmp_path: Path) -> None:
    expired = archive(tmp_path, 2025, 12, 30)
    older_duplicate = archive(tmp_path, 2026, 1, 2)
    monthly = archive(tmp_path, 2026, 1, 27)
    daily = archive(tmp_path, 2026, 12, 2)
    corrupt = archive(tmp_path, 2025, 11, 1)
    (corrupt / backup.ARCHIVE).write_bytes(b"bad")
    historical = tmp_path / "phase225a-private"
    historical.mkdir()
    backup.retain(tmp_path, date(2026, 12, 4))
    assert (
        monthly.exists() and daily.exists() and historical.exists() and corrupt.exists()
    )
    assert not expired.exists() and not older_duplicate.exists()
    with pytest.raises(backup.BackupError, match="integrity"):
        backup.validated(corrupt)


def test_failure_skips_retention_and_releases_deployment_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prior = archive(tmp_path, 2026, 1, 1)
    before = backup.digest(prior / backup.ARCHIVE)
    monkeypatch.setattr(backup, "ROOT", tmp_path)
    monkeypatch.setattr(backup, "CONTROL", tmp_path)
    monkeypatch.setattr(backup, "report_idle", lambda: True)
    monkeypatch.setattr(backup, "production_settings", dict)
    monkeypatch.setattr(backup, "production_connection", lambda _: {})
    monkeypatch.setattr(backup, "production_tools", lambda: None)

    def broken(*args: object) -> None:
        raise backup.BackupError("offline archive verification failed")

    monkeypatch.setattr(backup, "create_backup", broken)
    with pytest.raises(backup.BackupError, match="verification failed"):
        backup.scheduled_backup(tmp_path)
    assert backup.digest(prior / backup.ARCHIVE) == before
    assert not (tmp_path / ".update.lock").exists()


def test_busy_report_defers_with_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps = []
    monkeypatch.setattr(backup, "CONTROL", tmp_path)
    monkeypatch.setattr(backup, "report_idle", lambda: False)
    monkeypatch.setattr(backup.time, "sleep", sleeps.append)
    with pytest.raises(backup.BackupError, match="still active"):
        backup.scheduled_backup(tmp_path)
    assert sleeps == [300, 300, 300]


def test_warning_is_secret_free_and_has_one_attempt_per_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    envelopes = []

    class Transport:
        def __init__(self, key: str) -> None:
            assert key == "synthetic-token"

        def send(self, envelope: object) -> None:
            envelopes.append(envelope)
            raise RuntimeError("synthetic ambiguous delivery")

    monkeypatch.setattr(backup, "ResendEmailTransport", Transport)
    settings = {
        "PAMS_EMAIL_FROM": "sender@example.invalid",
        "PAMS_EMAIL_TO": "recipient@example.invalid",
        "PAMS_RESEND_API_KEY": "synthetic-token",
        "PAMS_DATABASE_URL": "synthetic-db",
    }

    def send() -> None:
        backup.send_warning(settings, tmp_path)

    today = date(2026, 12, 4)
    with pytest.raises(RuntimeError, match="ambiguous"):
        backup.notify_once(tmp_path, today, send)
    backup.notify_once(tmp_path, today, send)
    assert len(envelopes) == 1
    assert not envelopes[0].inline_images
    assert "synthetic-token" not in repr(envelopes[0]) and "synthetic-db" not in repr(
        envelopes[0]
    )


def test_dump_password_only_on_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        assert "synthetic-secret" not in " ".join(args)
        assert kwargs["input"] == b"synthetic-secret\n"
        assert kwargs["stderr"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(backup.subprocess, "run", run)
    backup.Tools(["docker"], []).write(
        tmp_path / "fixture.dump",
        dict(
            host="localhost",
            port=5432,
            user="tester",
            dbname="synthetic",
            password="synthetic-secret",
        ),
        "synthetic-snapshot",
        ["transactions"],
    )
