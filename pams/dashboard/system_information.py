"""Dashboard version diagnostics using the local Git installation."""

import os
import platform
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from time import monotonic

import streamlit as st

from pams import __version__

_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CACHE_SECONDS = 15 * 60
_NETWORK_SECONDS = 5


@dataclass(frozen=True)
class UpdateCheck:
    remote: str | None
    status: str
    checked_at: datetime | None = None


def _git(
    repository: Path, *args: str, timeout: float = 2
) -> subprocess.CompletedProcess[str]:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GCM_INTERACTIVE="never",
        GIT_OPTIONAL_LOCKS="0",
        SSH_ASKPASS_REQUIRE="never",
    )
    return subprocess.run(
        ["git", "-C", str(repository), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        start_new_session=os.name == "posix",
    )


def current_commit(root: Path) -> str | None:
    """Identify the running checkout or an exported release with Git metadata."""
    try:
        if (root / ".git").exists():
            result = _git(root, "rev-parse", "--verify", "HEAD")
            value = result.stdout.strip() if result.returncode == 0 else ""
        else:
            with (root / "release-git.txt").open(encoding="ascii") as metadata:
                value = metadata.readline(66).strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    return value if _SHA.fullmatch(value) else None


def check_updates(repository: Path, current: str) -> UpdateCheck:
    """Check origin/main and prove ancestry without changing refs or the worktree."""
    remote = None
    deadline = monotonic() + _NETWORK_SECONDS
    status = "Offline"

    def timeout() -> float:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("git", _NETWORK_SECONDS)
        return remaining

    try:
        source = _git(
            repository,
            "ls-remote",
            "--exit-code",
            "origin",
            "refs/heads/main",
            timeout=timeout(),
        )
        if source.returncode == 2:
            status = "Unavailable"
        elif source.returncode == 0:
            value, _, ref = source.stdout.strip().partition("\t")
            if ref == "refs/heads/main" and _SHA.fullmatch(value):
                remote = value
                if current == remote:
                    status = "Up to date"
                else:
                    status = "Version mismatch"
                    present = _git(
                        repository,
                        "cat-file",
                        "-e",
                        f"{remote}^{{commit}}",
                        timeout=timeout(),
                    )
                    if present.returncode != 0:
                        # Download objects only. Suppress ref mapping, FETCH_HEAD and maintenance.
                        fetched = _git(
                            repository,
                            "fetch",
                            "--no-tags",
                            "--no-write-fetch-head",
                            "--no-auto-maintenance",
                            "--refmap=",
                            "origin",
                            remote,
                            timeout=timeout(),
                        )
                        if fetched.returncode != 0:
                            return UpdateCheck(
                                remote, status, datetime.now().astimezone()
                            )
                    ancestry = _git(
                        repository,
                        "merge-base",
                        "--is-ancestor",
                        current,
                        remote,
                        timeout=timeout(),
                    )
                    if ancestry.returncode == 0:
                        status = "Update available"
            else:
                status = "Unavailable"
    except (OSError, subprocess.SubprocessError):
        if remote is None:
            status = "Offline"
    return UpdateCheck(remote, status, datetime.now().astimezone())


@st.cache_data(ttl=_CACHE_SECONDS, show_spinner=False)
def _cached_check(repository: Path, current: str) -> UpdateCheck:
    return check_updates(repository, current)


def render_system_information(
    root: Path, environment: str | None, backend: str | None, schema_version: int | None
) -> None:
    """Show diagnostics independently of the portfolio and without exposing settings."""
    current = current_commit(root)
    configured = os.environ.get("PAMS_UPDATE_GIT_REPOSITORY")
    repository = Path(configured).expanduser() if configured else root
    has_repository = configured or (root / ".git").exists()
    labels = dict.fromkeys(("development", "test", "staging"), "DEV")
    labels["production"] = "PRODUCTION"
    with st.sidebar.expander("System Information"):
        if has_repository and current is not None:
            if st.button("Check for Updates"):
                _cached_check.clear(repository, current)
            check = _cached_check(repository, current)
        else:
            st.button("Check for Updates", disabled=True)
            check = UpdateCheck(None, "Unavailable")
        show_full = st.checkbox("Show full Git SHAs")
        st.text(f"Application Version: {__version__}")
        st.text(f"Environment: {labels.get(environment, "Unknown")}")
        local_label = (current if show_full else current[:8]) if current else "Unknown"
        remote_label = (
            (check.remote if show_full else check.remote[:8])
            if check.remote
            else "Unavailable"
        )
        st.text(f"Current Git Commit: {local_label}")
        st.text(f"GitHub Latest main Commit: {remote_label}")
        st.text(f"Update Status: {check.status}")
        st.text(f"Host Platform: {platform.system() or 'Unknown'}")
        st.text(f"Python Version: {platform.python_version()}")
        st.text(f"Database Backend: {backend or 'Unknown'}")
        st.text(
            f"Database Schema Version: {schema_version if schema_version is not None else 'Unknown'}"
        )
        timestamp = (
            check.checked_at.isoformat(timespec="seconds")
            if check.checked_at
            else "Unavailable"
        )
        st.text(f"Last Update Check Time: {timestamp}")
        if check.status == "Update available":
            st.caption(
                "A newer main commit is available. Deployment requires separate approval."
            )
