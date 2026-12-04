"""Operator-invoked PAMS release management. No database migration or report send."""

import argparse
import base64
import io
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

REPOSITORY = "StephenLiuTech/taiwan-stock-dashboard"
JOBS = {
    "quality (ubuntu-latest)",
    "quality (windows-latest)",
    "quality (macos-15)",
    "postgresql-integration",
}
LABELS = ("com.stephen.pams", "com.stephen.pams-daily-report")
SHA = re.compile(r"[0-9a-f]{40}")
WINDOWS = os.name == "nt"


class UpdateError(Exception):
    """A diagnostic safe to display without tool output or credentials."""


def invoke(
    *args: str,
    cwd: Path | None = None,
    timeout: int = 30,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            env=env,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise UpdateError(f"{Path(args[0]).name} unavailable or timed out") from None


def checked(
    *args: str,
    cwd: Path | None = None,
    timeout: int = 30,
    env: dict[str, str] | None = None,
) -> bytes:
    result = invoke(*args, cwd=cwd, timeout=timeout, env=env)
    if result.returncode:
        raise UpdateError(f"{Path(args[0]).name} command failed")
    return result.stdout


def quiet_checked(
    *args: str,
    cwd: Path | None = None,
    timeout: int = 30,
    env: dict[str, str] | None = None,
) -> None:
    try:
        result = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise UpdateError(f"{Path(args[0]).name} unavailable or timed out") from None
    if result.returncode:
        raise UpdateError(f"{Path(args[0]).name} command failed")


def atomic_write(path: Path, value: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        pending = Path(out.name)
        try:
            out.write(value)
            out.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def release_sha(root: Path) -> str:
    metadata = root / "release-git.txt"
    exported: str | None = None
    checkout: str | None = None
    if metadata.is_file():
        with metadata.open(encoding="ascii") as source:
            exported = source.readline(42).strip()
        if not SHA.fullmatch(exported):
            raise UpdateError("Release SHA unavailable")
    if (root / ".git").exists():
        result = invoke("git", "-C", str(root), "rev-parse", "HEAD")
        candidate = result.stdout.decode(errors="replace").strip()
        if result.returncode or not SHA.fullmatch(candidate):
            raise UpdateError("Release Git checkout is invalid")
        checkout = candidate
    if exported and checkout and exported != checkout:
        raise UpdateError("Release Git metadata mismatch")
    if not (checkout or exported):
        raise UpdateError("Release SHA unavailable")
    return checkout or exported  # type: ignore[return-value]


def python_for(root: Path) -> Path:
    return root / (
        ".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python"
    )


def verify_health(port: int = 8501, attempts: int = 20) -> None:
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/_stcore/health", timeout=2
            ) as response:
                if response.read() == b"ok":
                    return
        except OSError:
            pass
        if attempts > 1:
            time.sleep(1)
    raise UpdateError("Dashboard health check failed")


def report_window(now: datetime) -> bool:
    taipei = now.astimezone(timezone(timedelta(hours=8)))
    return (15, 30) <= (taipei.hour, taipei.minute) < (17, 0)


@dataclass(frozen=True)
class Release:
    sha: str
    path: str

    @classmethod
    def read(cls, root: Path) -> "Release":
        return cls(release_sha(root), str(root))


class Mac:
    def __init__(self, control: Path) -> None:
        self.control = control
        self.agents = Path.home() / "Library/LaunchAgents"
        self.domain = f"gui/{os.getuid()}"

    def live(self, label: str) -> subprocess.CompletedProcess[bytes]:
        return invoke("launchctl", "print", f"{self.domain}/{label}")

    def files(self) -> list[Path]:
        return [self.agents / f"{label}.plist" for label in LABELS]

    def snapshot(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in self.files()}

    def current(self) -> Release:
        dash, report = map(plistlib.loads, self.snapshot().values())
        root = Path(dash["WorkingDirectory"])
        args = dash["ProgramArguments"]
        report_path = Path(report["ProgramArguments"][1])
        if (
            report["WorkingDirectory"] != str(root)
            or args[0] != str(python_for(root))
            or args[2:6] != ["-m", "streamlit", "run", "app.py"]
            or "--server.port=8501" not in args
            or "--server.address=127.0.0.1" not in args
            or report["StartCalendarInterval"] != {"Hour": 16, "Minute": 0}
            or report.get("RunAtLoad")
            or report.get("KeepAlive")
            or f'PROJECT="{root}"' not in report_path.read_text()
            or args[1] not in report_path.read_text()
        ):
            raise UpdateError("Unexpected Dashboard or Daily Report Launcher layout")
        for label in LABELS:
            state = self.live(label)
            if state.returncode or str(root).encode() not in state.stdout:
                raise UpdateError("Loaded LaunchAgent does not match the release")
        pid = re.search(rb"(?m)^\s*pid = (\d+)\s*$", self.live(LABELS[0]).stdout)
        if (
            not pid
            or f"n{root}".encode()
            not in checked(
                "lsof", "-a", "-p", pid[1].decode(), "-d", "cwd", "-Fn"
            ).splitlines()
        ):
            raise UpdateError("Live Dashboard release could not be verified")
        return Release.read(root)

    def guard(self) -> None:
        if report_window(datetime.now(UTC)):
            raise UpdateError("Daily Report protection window 15:30–17:00 Asia/Taipei")
        state = self.live(LABELS[1])
        if state.returncode == 0 and b"\n\tstate = not running\n" not in state.stdout:
            raise UpdateError("Daily Report is running")

    def config(self) -> Path:
        dash = plistlib.loads(self.files()[0].read_bytes())
        launcher = Path(dash["ProgramArguments"][1])
        match = re.search(
            r"load_dotenv\((['\"])(.*?)\1, override=False\)", launcher.read_text()
        )
        if not match or not Path(match[2]).is_file():
            raise UpdateError("External production configuration could not be verified")
        return Path(match[2])

    def previous(self) -> tuple[Release, dict[Path, bytes]]:
        backup = self.config().parent / "rollback"
        if not backup.is_dir():
            raise UpdateError("No prior deployment recorded by this tool")
        files = {path: (backup / path.name).read_bytes() for path in self.files()}
        dash, report = map(plistlib.loads, files.values())
        root = Path(dash["WorkingDirectory"])
        args = dash["ProgramArguments"]
        if (
            dash["Label"] != LABELS[0]
            or report["Label"] != LABELS[1]
            or args[0] != str(python_for(root))
            or args[2:6] != ["-m", "streamlit", "run", "app.py"]
            or "--server.port=8501" not in args
            or "--server.address=127.0.0.1" not in args
            or report["WorkingDirectory"] != str(root)
            or report["StartCalendarInterval"] != {"Hour": 16, "Minute": 0}
            or report.get("RunAtLoad")
            or report.get("KeepAlive")
        ):
            raise UpdateError("Prior LaunchAgent backup is incompatible")
        return Release.read(root), files

    def candidate(self, source: Release, target: Release) -> dict[Path, bytes]:
        dash_path, report_path = self.files()
        dash = plistlib.loads(dash_path.read_bytes())
        report = plistlib.loads(report_path.read_bytes())
        args = dash["ProgramArguments"]
        wrapper = Path(report["ProgramArguments"][1]).read_text()
        wrapper, count = re.subn(
            r'^PROJECT="[^"\n]*"$',
            lambda _: f'PROJECT="{target.path}"',
            wrapper,
            flags=re.M,
        )
        if count != 1 or source.path == target.path:
            raise UpdateError("Unsupported Daily Report wrapper")
        wrapper_path = Path(target.path) / "run_daily_report_mac.sh"
        atomic_write(wrapper_path, wrapper.encode())
        checked("/bin/zsh", "-n", str(wrapper_path))
        dash["ProgramArguments"] = [str(python_for(Path(target.path))), *args[1:]]
        report["ProgramArguments"] = ["/bin/zsh", str(wrapper_path)]
        dash["WorkingDirectory"] = report["WorkingDirectory"] = target.path
        return {dash_path: plistlib.dumps(dash), report_path: plistlib.dumps(report)}

    def activate(self, files: dict[Path, bytes]) -> None:
        for label, path in zip(LABELS, self.files(), strict=True):
            self.guard()
            if self.live(label).returncode == 0:
                checked("launchctl", "bootout", f"{self.domain}/{label}")
                for _ in range(30):
                    if self.live(label).returncode:
                        break
                    time.sleep(0.5)
                else:
                    raise UpdateError("LaunchAgent did not unload")
            atomic_write(path, files[path])
            checked("launchctl", "bootstrap", self.domain, str(path))
            if label == LABELS[1]:
                state = self.live(label).stdout
                if (
                    b"\n\truns = 0\n" not in state
                    or b"\n\tstate = not running\n" not in state
                ):
                    raise UpdateError("Daily Report did not remain idle")


class Windows:
    """Uses unchanged start/stop scripts and an explicit release-pointer contract."""

    def __init__(self, control: Path) -> None:
        self.control = control
        descriptor = control / "update-layout.json"
        if not descriptor.is_file():
            raise UpdateError(
                "Windows launcher integration requires update-layout.json"
            )
        self.layout = json.loads(descriptor.read_text(encoding="utf-8"))
        self.pointer = control / self.layout["release_pointer"]
        self.port = int(self.layout.get("port", 8501))
        self.pid_file = control / self.layout.get("pid_file", "production.pid")
        self.attestation = control / self.layout.get(
            "attestation", "runtime-attestation.json"
        )
        self.start_script = control / self.layout.get(
            "start_script", "start-production.ps1"
        )
        self.stop_script = control / self.layout.get(
            "stop_script", "stop-production.ps1"
        )
        if (
            self.pointer.parent.resolve() != control.resolve()
            or self.pointer.is_symlink()
            or not 1 <= self.port <= 65535
            or any(
                path.parent.resolve() != control.resolve()
                for path in (
                    self.pid_file,
                    self.attestation,
                    self.start_script,
                    self.stop_script,
                )
            )
        ):
            raise UpdateError("Invalid Windows release pointer")

    def snapshot(self) -> dict[Path, bytes]:
        return {self.pointer: self.pointer.read_bytes()}

    def config(self) -> Path:
        return Path(self.layout["production_env"])

    def guard(self) -> None:
        # Windows runs Dashboard only. Daily Report remains on Mac mini.
        return None

    def current(self) -> Release:
        root = Path(self.pointer.read_text(encoding="utf-8").strip())
        release = Release.read(root)
        try:
            expected_pid = int(self.pid_file.read_text(encoding="ascii").strip())
            attestation = json.loads(self.attestation.read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            raise UpdateError("Windows Runtime attestation is invalid") from None
        command = (
            f"$listener = @(Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort {self.port} "
            "-State Listen -ErrorAction Stop); if ($listener.Count -ne 1) { exit 1 }; "
            "$listener[0].OwningProcess; "
            "(Get-CimInstance Win32_Process -Filter ('ProcessId=' + $listener[0].OwningProcess)).CommandLine"
        )
        lines = (
            checked(
                "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command
            )
            .decode(errors="replace")
            .splitlines()
        )
        if (
            len(lines) < 2
            or int(lines[0]) != expected_pid
            or "-m streamlit run" not in " ".join(lines[1:]).casefold()
            or str(root / "app.py").casefold() not in " ".join(lines[1:]).casefold()
            or attestation.get("commit") != release.sha
            or Path(attestation.get("release", "")).resolve() != root.resolve()
            or Path(attestation.get("python_executable", "")).resolve()
            != python_for(root).resolve()
            or int(attestation.get("port", -1)) != self.port
        ):
            raise UpdateError(
                "Windows listener does not match release pointer and Runtime attestation"
            )
        return release

    def candidate(self, source: Release, target: Release) -> dict[Path, bytes]:
        if source == target:
            raise UpdateError("Release already active")
        return {self.pointer: (target.path + "\n").encode("utf-8")}

    def activate(self, files: dict[Path, bytes]) -> None:
        quiet_checked(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(self.stop_script),
            cwd=self.control,
        )
        atomic_write(self.pointer, files[self.pointer])
        quiet_checked(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(self.start_script),
            cwd=self.control,
        )


class GitHub:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GIT_", "PAMS_"))
        }
        self.env.update(
            GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GH_PROMPT_DISABLED="1"
        )
        url = self.git("remote", "get-url", "origin").decode().strip()
        if url not in {
            f"https://github.com/{REPOSITORY}.git",
            f"https://github.com/{REPOSITORY}",
            f"git@github.com:{REPOSITORY}.git",
        }:
            raise UpdateError(
                "Reference checkout does not use the expected PAMS origin"
            )

    def git(self, *args: str) -> bytes:
        return checked("git", "-C", str(self.repo), *args, env=self.env)

    def latest(self) -> str:
        try:
            reply = self.git("ls-remote", "--exit-code", "origin", "refs/heads/main")
        except UpdateError:
            raise UpdateError(
                "GitHub Offline or origin authentication failed"
            ) from None
        sha, _, ref = reply.decode().strip().partition("\t")
        if ref != "refs/heads/main" or not SHA.fullmatch(sha):
            raise UpdateError("GitHub main SHA unavailable")
        return sha

    def approved(self, sha: str) -> None:
        def api(endpoint: str) -> dict:
            return json.loads(
                checked(
                    "gh", "api", f"repos/{REPOSITORY}/actions/{endpoint}", env=self.env
                )
            )

        runs = api(f"workflows/ci.yml/runs?branch=main&event=push&head_sha={sha}")[
            "workflow_runs"
        ]
        if not runs or runs[0]["head_sha"] != sha or runs[0]["conclusion"] != "success":
            raise UpdateError("Required main CI is unavailable, pending or failed")
        jobs = api(f"runs/{runs[0]['id']}/jobs")["jobs"]
        if not JOBS <= {job["name"] for job in jobs if job["conclusion"] == "success"}:
            raise UpdateError("Required CI jobs have not all passed")

    def is_update(self, previous: str, target: str) -> bool:
        self.git(
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--no-auto-maintenance",
            "--no-recurse-submodules",
            "--refmap=",
            "origin",
            target,
        )
        result = invoke(
            "git",
            "-C",
            str(self.repo),
            "merge-base",
            "--is-ancestor",
            previous,
            target,
            env=self.env,
        )
        return result.returncode == 0

    def validate_range(self, previous: str, target: str) -> None:
        if not self.is_update(previous, target):
            raise UpdateError("Current release is not a proven ancestor of main")
        if self.git(
            "diff", "--name-only", previous, target, "--", "database", ":(glob)**/*.sql"
        ):
            raise UpdateError(
                "Database structure or maintenance code changed; review before updating"
            )
        changed = self.git(
            "diff",
            "--unified=0",
            previous,
            target,
            "--",
            "app.py",
            "pams",
            "repositories",
        )
        if re.search(
            rb"(?im)^\+.*(?:initialize_schema\s*\(|\b(?:CREATE|ALTER|DROP)\s+(?:TABLE|INDEX|SCHEMA)\b)",
            changed,
        ):
            raise UpdateError("Database initialization or DDL change requires review")


SMOKE = """
import socket
import subprocess
import sys
import time
import urllib.request
from os import environ
from pathlib import Path

from pams.application import DemoDataUseCase
from pams.composition import compose_operations
from pams.dashboard.system_information import current_commit

app = Path(sys.argv[1])
data = Path.cwd() / "synthetic.db"
DemoDataUseCase(Path.cwd() / "never-production.db").execute(data)
environ["PAMS_DATABASE_URL"] = "sqlite:///" + data.as_posix()
with compose_operations(data) as application:
    assert application.database_schema_version == 17
    assert application.valuate_portfolio.execute().holdings
assert current_commit(app.parent) == sys.argv[2]
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
with subprocess.Popen(
    [sys.executable, "-I", "-m", "streamlit", "run", str(app),
     "--server.address=127.0.0.1", "--server.headless=true",
     "--browser.gatherUsageStats=false", f"--server.port={port}"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
) as dashboard:
    try:
        deadline = time.monotonic() + 15
        while dashboard.poll() is None and time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/_stcore/health", timeout=1) as reply:
                    if reply.read() == b"ok" and dashboard.poll() is None:
                        break
            except OSError:
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError("Synthetic Dashboard health failed")
    finally:
        if dashboard.poll() is None:
            dashboard.terminate()
            try:
                dashboard.wait(timeout=3)
            except subprocess.TimeoutExpired:
                dashboard.kill()
"""
SCHEMA_CHECK = """
import sys
from dotenv import dotenv_values
from database.provider import open_database
from database.schema import SCHEMA_VERSION
assert SCHEMA_VERSION == 17
settings = dotenv_values(sys.argv[1])
url = settings["PAMS_DATABASE_URL"]
assert url.startswith(("postgresql://", "postgres://"))
handle = open_database(url)
try:
    handle.connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    assert handle.connection.execute("SHOW transaction_read_only").fetchone()[0] == "on"
    assert handle.validate_schema() == 17
finally:
    handle.connection.rollback()
    handle.connection.close()
"""


def clean_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            (
                "PAMS_",
                "PYTHONPATH",
                "PYTHONHOME",
                "UV_PROJECT_ENVIRONMENT",
                "VIRTUAL_ENV",
            )
        )
    }


def configure_windows_release_acl(root: Path, permission: str) -> None:
    """Protect a release root without touching uv hard-linked package files."""
    if not WINDOWS:
        return
    identity = checked("whoami.exe", "/user", "/fo", "csv", "/nh").decode(
        errors="replace"
    )
    match = re.search(r"S-1-5(?:-\d+)+", identity)
    if not match or permission not in {"F", "RX"}:
        raise UpdateError("Windows release ACL identity is unavailable")
    grants = (
        "*S-1-5-18:(OI)(CI)F",
        "*S-1-5-32-544:(OI)(CI)F",
        f"*{match.group()}:(OI)(CI){permission}",
    )
    try:
        checked(
            "icacls.exe",
            str(root),
            "/inheritance:r",
            "/grant:r",
            *grants,
        )
    except UpdateError:
        raise UpdateError("Windows release ACL initialization failed") from None


def install_release(github: GitHub, control: Path, sha: str, uv: str) -> Release:
    root = Path(tempfile.mkdtemp(prefix=f"release-{sha[:8]}-", dir=control))
    configure_windows_release_acl(root, "F")
    with zipfile.ZipFile(
        io.BytesIO(github.git("archive", "--format=zip", sha))
    ) as archive:
        archive.extractall(root)
    tree = github.git("rev-parse", f"{sha}^{{tree}}").decode().strip()
    (root / "release-git.txt").write_text(f"{sha}\n{tree}\n", encoding="ascii")
    env = clean_env()
    env["UV_PROJECT_ENVIRONMENT"] = str(root / ".venv")
    if WINDOWS:
        # uv hard links share one Windows security descriptor with its cache and
        # other releases. Copies keep release ACLs isolated.
        env["UV_LINK_MODE"] = "copy"
    try:
        checked(
            uv,
            "sync",
            "--locked",
            "--no-dev",
            "--no-editable",
            "--reinstall-package",
            "pams",
            "--python",
            "3.12",
            cwd=root,
            env=env,
            timeout=600,
        )
    except UpdateError:
        raise UpdateError("Candidate locked Runtime installation failed") from None
    with tempfile.TemporaryDirectory(prefix="pams-synthetic-") as temp:
        env.update(PAMS_ENVIRONMENT="test", MPLCONFIGDIR=temp)
        try:
            checked(
                str(python_for(root)),
                "-I",
                "-c",
                SMOKE,
                str(root / "app.py"),
                sha,
                cwd=Path(temp),
                env=env,
                timeout=60,
            )
        except UpdateError:
            raise UpdateError(
                "Candidate synthetic Dashboard smoke test failed"
            ) from None
    configure_windows_release_acl(root, "RX")
    return Release.read(root)


def database_check(release: Release, configuration: Path) -> None:
    try:
        checked(
            str(python_for(Path(release.path))),
            "-I",
            "-c",
            SCHEMA_CHECK,
            str(configuration),
            cwd=configuration.parent,
            env=clean_env(),
            timeout=20,
        )
    except UpdateError:
        raise UpdateError("Read-only PostgreSQL Schema 17 validation failed") from None


def process(
    action: str, platform: Mac | Windows, github: GitHub | None, uv: str
) -> None:
    state = platform.control / "deployment-state.json"
    current = platform.current()
    print(f"Current SHA {current.sha}")
    if action == "status":
        print(f"Release {current.path}")
        if state.is_file():
            saved = json.loads(state.read_text())
            if saved["current"] == asdict(current):
                print(
                    f"Previous SHA {saved['previous']['sha']}; {saved['result']}; {saved['time']}"
                )
        return
    if action == "check":
        assert github is not None
        latest = github.latest()
        status = "Up to date"
        if latest != current.sha:
            status = (
                "Update available"
                if github.is_update(current.sha, latest)
                else "Version mismatch"
            )
        print(f"GitHub main {latest}; {status}")
        return
    platform.guard()
    old_files = platform.snapshot()
    if action == "update":
        assert github is not None
        latest = github.latest()
        if latest == current.sha:
            print("Up to date")
            return
        github.approved(latest)
        github.validate_range(current.sha, latest)
        target = install_release(github, platform.control, latest, uv)
        files = platform.candidate(current, target)
        if github.latest() != latest:
            raise UpdateError("GitHub main advanced during preparation")
        github.approved(latest)
    else:
        if not state.is_file():
            if not isinstance(platform, Mac):
                raise UpdateError("No prior deployment recorded by this tool")
            target, files = platform.previous()
        else:
            saved = json.loads(state.read_text())
            if saved["current"] != asdict(current):
                raise UpdateError("Active release differs from deployment record")
            target = Release(**saved["previous"])
            files = {
                Path(name): base64.b64decode(data)
                for name, data in saved["previous_launchers"].items()
            }
        if set(files) != set(old_files):
            raise UpdateError(
                "Rollback launcher paths differ from active launcher paths"
            )
    if Release.read(Path(target.path)) != target:
        raise UpdateError("Candidate release metadata mismatch")
    database_check(target, platform.config())
    platform.guard()
    if platform.current() != current or platform.snapshot() != old_files:
        raise UpdateError("Active launchers changed during preparation")
    record = {
        "current": asdict(target),
        "previous": asdict(current),
        "previous_launchers": {
            str(path): base64.b64encode(data).decode()
            for path, data in old_files.items()
        },
        "time": datetime.now(UTC).isoformat(),
        "result": "PASS",
    }
    recovery = platform.control / "deployment-recovery.json"
    if recovery.exists():
        raise UpdateError("Unresolved previous deployment recovery record")
    atomic_write(recovery, json.dumps(record).encode())
    try:
        platform.activate(files)
        verify_health(platform.port if isinstance(platform, Windows) else 8501)
        if platform.current() != target:
            raise UpdateError("Live Runtime verification failed")
        atomic_write(state, json.dumps(record).encode())
    except (Exception, KeyboardInterrupt):
        try:
            platform.activate(old_files)
            verify_health(platform.port if isinstance(platform, Windows) else 8501)
            if platform.current() != current:
                raise UpdateError("Rollback live verification failed")
        except (Exception, KeyboardInterrupt):
            raise UpdateError(
                "Rollback could not be verified; retain deployment-recovery.json"
            ) from None
        atomic_write(
            platform.control / "deployment-last-failure.json",
            json.dumps(
                {
                    **record,
                    "current": asdict(current),
                    "attempted": asdict(target),
                    "result": "ROLLED BACK",
                    "previous_launchers": {},
                }
            ).encode(),
        )
        recovery.unlink()
        print(f"ROLLED BACK to {current.sha}")
        raise UpdateError("Deployment failed; previous Runtime restored") from None
    recovery.unlink()
    print(f"PASS {target.sha}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", type=str.lower, choices=("check", "update", "status", "rollback")
    )
    parser.add_argument(
        "--repo", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument("--control", type=Path)
    parser.add_argument("--uv", default="uv")
    args = parser.parse_args()
    try:
        if sys.platform == "darwin":
            os.umask(0o077)
            platform = Mac(
                args.control or Path.home() / "Library/Application Support/PAMS"
            )
        elif sys.platform == "win32":
            platform = Windows(args.control or Path(r"C:\Projects\PAMS\deployment"))
        else:
            raise UpdateError("Production Launcher is supported on macOS and Windows")
        github = GitHub(args.repo) if args.action in {"check", "update"} else None
        if args.action in {"check", "status"}:
            process(args.action, platform, github, args.uv)
            return 0
        lock = platform.control / ".update.lock"
        try:
            lock.mkdir()
        except FileExistsError:
            raise UpdateError(
                "Another deployment is active or an interrupted lock requires review"
            ) from None
        try:
            process(args.action, platform, github, args.uv)
        finally:
            lock.rmdir()
    except (UpdateError, OSError, ValueError, KeyError, IndexError, TypeError) as error:
        print(
            (
                str(error)
                if isinstance(error, UpdateError)
                else "Deployment configuration or tool response invalid"
            ),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
