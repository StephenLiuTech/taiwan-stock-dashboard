"""Version checks against local Git history and simulated transport failures."""

import shutil
import subprocess
from pathlib import Path

import pytest

from pams.dashboard import system_information as info


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, stderr=subprocess.PIPE
    ).strip()


@pytest.mark.skipif(not shutil.which("git"), reason="Git is unavailable")
def test_git_history_and_reference_safety(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "main")
    git(origin, "config", "user.name", "Synthetic")
    git(origin, "config", "user.email", "test@example.invalid")
    git(origin, "commit", "--allow-empty", "-m", "base")
    base = git(origin, "rev-parse", "HEAD")
    git(tmp_path, "clone", str(origin), "local")
    local = tmp_path / "local"
    git(local, "config", "user.name", "Synthetic")
    git(local, "config", "user.email", "test@example.invalid")
    assert info.current_commit(local) == base
    assert info.check_updates(local, base).status == "Up to date"

    git(local, "commit", "--allow-empty", "-m", "local change")
    local_head = git(local, "rev-parse", "HEAD")
    assert info.check_updates(local, local_head).status == "Version mismatch"

    git(origin, "commit", "--allow-empty", "-m", "upstream change")
    remote = git(origin, "rev-parse", "HEAD")
    refs = git(local, "show-ref")
    assert not (local / ".git/FETCH_HEAD").exists()
    (local / "untracked.txt").write_text("keep", encoding="utf-8")
    check = info.check_updates(local, base)
    assert (check.status, check.remote) == ("Update available", remote)
    assert check.checked_at is not None and check.checked_at.utcoffset() is not None
    assert info.check_updates(local, local_head).status == "Version mismatch"
    assert info.check_updates(local, "a" * 40).status == "Version mismatch"
    assert git(local, "show-ref") == refs
    assert not (local / ".git/FETCH_HEAD").exists()
    assert git(local, "rev-parse", "HEAD") == local_head
    assert (local / "untracked.txt").read_text(encoding="utf-8") == "keep"


def test_archive_and_missing_git_metadata(tmp_path: Path) -> None:
    assert info.current_commit(tmp_path) is None
    metadata = tmp_path / "release-git.txt"
    metadata.write_text("credential-like invalid value\n", encoding="ascii")
    assert info.current_commit(tmp_path) is None
    metadata.write_text("b" * 40 + "\n" + "c" * 40, encoding="ascii")
    assert info.current_commit(tmp_path) == "b" * 40


@pytest.mark.parametrize("times_out", [False, True])
def test_offline_never_returns_git_error_details(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, times_out: bool
) -> None:
    def unavailable(*args: object, timeout: float) -> subprocess.CompletedProcess[str]:
        assert 0 < timeout <= 5
        if times_out:
            raise subprocess.TimeoutExpired("git", timeout, stderr="sensitive detail")
        return subprocess.CompletedProcess(args, 128, "", "sensitive detail")

    monkeypatch.setattr(info, "_git", unavailable)
    result = info.check_updates(tmp_path, "a" * 40)
    assert result.status == "Offline" and result.remote is None
    assert "sensitive" not in repr(result)
