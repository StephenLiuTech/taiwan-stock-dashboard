"""Deployment orchestration with temporary releases and simulated services."""

import io
import json
import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts import production_update as update


class Launcher:
    def __init__(self, root: Path, current: update.Release) -> None:
        self.control = root
        self.launcher = root / "launcher"
        self.modified: list[bytes] = []
        self.launcher.write_bytes(current.path.encode())

    def current(self) -> update.Release:
        return update.Release.read(Path(self.launcher.read_text()))

    def guard(self) -> None:
        return None

    def snapshot(self) -> dict[Path, bytes]:
        return {self.launcher: self.launcher.read_bytes()}

    def config(self) -> Path:
        return self.control / "external.env"

    def candidate(
        self, source: update.Release, target: update.Release
    ) -> dict[Path, bytes]:
        assert source != target
        return {self.launcher: target.path.encode()}

    def activate(self, files: dict[Path, bytes]) -> None:
        content = files[self.launcher]
        self.modified.append(content)
        self.launcher.write_bytes(content)


class Remote:
    def __init__(self, sha: str) -> None:
        self.sha = sha
        self.ci = True

    def latest(self) -> str:
        if not self.sha:
            raise update.UpdateError("GitHub Offline")
        return self.sha

    def is_update(self, previous: str, target: str) -> bool:
        return previous != target

    def approved(self, sha: str) -> None:
        if not self.ci:
            raise update.UpdateError("Required CI is pending")

    def validate_range(self, previous: str, target: str) -> None:
        assert self.is_update(previous, target)


@pytest.fixture
def deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple:
    def release(sha: str) -> update.Release:
        path = tmp_path / sha[:8]
        path.mkdir()
        (path / "release-git.txt").write_text(sha + "\n", encoding="ascii")
        return update.Release.read(path)

    old, new = release("a" * 40), release("b" * 40)
    launcher = Launcher(tmp_path, old)
    remote = Remote(new.sha)
    monkeypatch.setattr(update, "install_release", lambda *_: new)
    monkeypatch.setattr(update, "database_check", lambda *_: None)
    monkeypatch.setattr(update, "verify_health", lambda _port=8501: None)
    return launcher, remote, old, new


def test_check_and_status_do_not_change_services(
    deployment: tuple, capsys: pytest.CaptureFixture
) -> None:
    launcher, remote, old, new = deployment
    update.process("status", launcher, None, "uv")
    update.process("check", launcher, remote, "uv")
    assert new.sha in capsys.readouterr().out
    assert not launcher.modified
    remote.sha = old.sha
    update.process("update", launcher, remote, "uv")
    assert "Up to date" in capsys.readouterr().out
    assert not launcher.modified


@pytest.mark.parametrize(
    ("stage", "message"),
    [
        ("offline", "Offline"),
        ("ci", "pending"),
        ("install", "installation"),
        ("smoke", "synthetic Dashboard"),
        ("schema", "Schema"),
    ],
)
def test_pre_activation_failures_preserve_current(
    deployment: tuple, monkeypatch: pytest.MonkeyPatch, stage: str, message: str
) -> None:
    launcher, remote, old, _ = deployment

    def fail(*args: object) -> None:
        raise update.UpdateError(message)

    if stage == "offline":
        remote.sha = ""
    elif stage == "ci":
        remote.ci = False
    elif stage == "schema":
        monkeypatch.setattr(update, "database_check", fail)
    else:
        monkeypatch.setattr(update, "install_release", fail)
    with pytest.raises(update.UpdateError, match=message):
        update.process("update", launcher, remote, "uv")
    assert launcher.current() == old and not launcher.modified


def test_failed_switch_restores_previous(
    deployment: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher, remote, old, new = deployment

    def health(_port: int = 8501) -> None:
        if launcher.current() == new:
            raise update.UpdateError("simulated service failure")

    monkeypatch.setattr(update, "verify_health", health)
    with pytest.raises(update.UpdateError, match="previous Runtime restored"):
        update.process("update", launcher, remote, "uv")
    assert launcher.current() == old
    assert len(launcher.modified) == 2
    assert not (launcher.control / "deployment-recovery.json").exists()


def test_success_and_manual_rollback(deployment: tuple) -> None:
    launcher, remote, old, new = deployment
    update.process("update", launcher, remote, "uv")
    assert launcher.current() == new
    state = json.loads((launcher.control / "deployment-state.json").read_text())
    assert state["previous"]["sha"] == old.sha and state["result"] == "PASS"
    update.process("rollback", launcher, None, "uv")
    assert launcher.current() == old
    assert Path(new.path).is_dir()


@pytest.mark.parametrize(
    ("hour", "minute", "blocked"),
    [(7, 29, False), (7, 30, True), (8, 59, True), (9, 0, False)],
)
def test_taipei_report_window(hour: int, minute: int, blocked: bool) -> None:
    assert (
        update.report_window(datetime(2026, 12, 1, hour, minute, tzinfo=UTC)) is blocked
    )


def test_commands_do_not_expose_stdout_or_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        update.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 1, b"password", b"token"
        ),
    )
    with pytest.raises(update.UpdateError) as failure:
        update.checked("git", "ls-remote")
    assert str(failure.value) == "git command failed"


def test_release_metadata_supports_checkout_and_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = "a" * 40
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    monkeypatch.setattr(
        update,
        "invoke",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, sha.encode(), b""),
    )
    assert update.Release.read(checkout).sha == sha

    exported = tmp_path / "exported"
    exported.mkdir()
    (exported / "release-git.txt").write_text(sha + "\n", encoding="ascii")
    assert update.Release.read(exported).sha == sha


def test_release_metadata_mismatch_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "release"
    root.mkdir()
    (root / ".git").mkdir()
    (root / "release-git.txt").write_text("a" * 40 + "\n", encoding="ascii")
    monkeypatch.setattr(
        update,
        "invoke",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 0, ("b" * 40).encode(), b""
        ),
    )
    with pytest.raises(update.UpdateError, match="metadata mismatch"):
        update.Release.read(root)


def test_windows_release_acl_is_root_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    def command(*args: str, **kwargs: object) -> bytes:
        calls.append(args)
        if args[0] == "whoami.exe":
            return b'"HOST\\user","S-1-5-21-1-2-3-1001"\r\n'
        return b""

    monkeypatch.setattr(update, "WINDOWS", True)
    monkeypatch.setattr(update, "checked", command)
    update.configure_windows_release_acl(tmp_path, "RX")
    assert calls[-1] == (
        "icacls.exe",
        str(tmp_path),
        "/inheritance:r",
        "/grant:r",
        "*S-1-5-18:(OI)(CI)F",
        "*S-1-5-32-544:(OI)(CI)F",
        "*S-1-5-21-1-2-3-1001:(OI)(CI)RX",
    )
    assert "/T" not in calls[-1]


def test_install_release_sets_full_then_read_execute_acl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = "a" * 40
    archive_bytes = io.BytesIO()
    with zipfile.ZipFile(archive_bytes, "w") as archive:
        archive.writestr("app.py", "")

    class Repository:
        @staticmethod
        def git(*args: str) -> bytes:
            if args[0] == "archive":
                return archive_bytes.getvalue()
            return ("b" * 40).encode()

    acl: list[tuple[Path, str]] = []
    installs: list[dict[str, str]] = []

    def command(*args: str, **kwargs: object) -> bytes:
        if args[:2] == ("uv", "sync"):
            installs.append(dict(kwargs["env"]))  # type: ignore[arg-type]
        return b""

    monkeypatch.setattr(update, "WINDOWS", True)
    monkeypatch.setattr(
        update,
        "configure_windows_release_acl",
        lambda root, mode: acl.append((root, mode)),
    )
    monkeypatch.setattr(update, "checked", command)
    release = update.install_release(Repository(), tmp_path, sha, "uv")  # type: ignore[arg-type]
    assert acl == [(Path(release.path), "F"), (Path(release.path), "RX")]
    assert installs[0]["UV_LINK_MODE"] == "copy"


def test_mac_guard_rejects_running_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OutsideWindow:
        @staticmethod
        def now(zone: object) -> datetime:
            return datetime(2026, 12, 1, 2, tzinfo=UTC)

    monkeypatch.setattr(update, "datetime", OutsideWindow)
    monkeypatch.setattr(
        update.Mac,
        "live",
        lambda *_: subprocess.CompletedProcess([], 0, b"\n\tstate = running\n", b""),
    )
    adapter = object.__new__(update.Mac)
    adapter.control = tmp_path
    with pytest.raises(update.UpdateError, match="Daily Report is running"):
        adapter.guard()


def test_windows_pointer_uses_existing_start_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pointer = tmp_path / "current-release.txt"
    pointer.write_text("previous", encoding="utf-8")
    (tmp_path / "update-layout.json").write_text(
        json.dumps(
            {
                "release_pointer": pointer.name,
                "production_env": str(tmp_path / "external.env"),
                "port": 18503,
            }
        ),
        encoding="utf-8",
    )
    events = []

    def command(*args: str, cwd: Path) -> bytes:
        assert cwd == tmp_path
        assert args[1:6] == (
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
        )
        events.append(
            (Path(args[-1]).name, pointer.read_text(encoding="utf-8").strip())
        )
        return b""

    monkeypatch.setattr(update, "quiet_checked", command)
    windows = update.Windows(tmp_path)
    assert windows.port == 18503
    previous = update.Release("a" * 40, "previous")
    new = update.Release("b" * 40, "candidate")
    backup = windows.snapshot()
    windows.activate(windows.candidate(previous, new))
    windows.activate(backup)
    assert events == [
        ("stop-production.ps1", "previous"),
        ("start-production.ps1", "candidate"),
        ("stop-production.ps1", "candidate"),
        ("start-production.ps1", "previous"),
    ]


def test_windows_current_uses_port_pid_and_attestation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = "a" * 40
    release = tmp_path / "release with spaces"
    release.mkdir()
    (release / "release-git.txt").write_text(sha + "\n", encoding="ascii")
    pointer = tmp_path / "current-release.txt"
    pointer.write_text(str(release) + "\n", encoding="utf-8")
    (tmp_path / "production.pid").write_text("4321\n", encoding="ascii")
    (tmp_path / "runtime-attestation.json").write_text(
        json.dumps(
            {
                "commit": sha,
                "release": str(release),
                "python_executable": str(update.python_for(release)),
                "port": 18503,
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "update-layout.json").write_text(
        json.dumps(
            {
                "release_pointer": pointer.name,
                "production_env": str(tmp_path / "external.env"),
                "port": 18503,
            }
        ),
        encoding="utf-8",
    )

    def command(*args: str, **kwargs: object) -> bytes:
        assert "18503" in args[-1]
        return f"4321\npython -m streamlit run {release / 'app.py'}\n".encode()

    monkeypatch.setattr(update, "checked", command)
    windows = update.Windows(tmp_path)
    assert windows.current() == update.Release(sha, str(release))
