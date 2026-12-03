from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values


def release_sha(root: Path) -> str:
    checkout = None
    metadata = None
    if (root / ".git").exists():
        checkout = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip()
    exported = root / "release-git.txt"
    if exported.is_file():
        metadata = exported.read_text(encoding="ascii").splitlines()[0].strip()
    if checkout and metadata and checkout != metadata:
        raise SystemExit("release Git metadata mismatch")
    sha = checkout or metadata
    if not sha or len(sha) != 40 or any(ch not in "0123456789abcdef" for ch in sha):
        raise SystemExit("release SHA unavailable")
    return sha


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--release", required=True)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--pid-file", required=True)
    parser.add_argument("--attestation", required=True)
    args = parser.parse_args()
    release = Path(args.release).resolve()
    config = Path(args.config).resolve()
    head = release_sha(release)
    if head != args.expected_commit:
        raise SystemExit(f"release commit mismatch: {head}")
    values = dotenv_values(config)
    if not values.get("PAMS_DATABASE_URL"):
        raise SystemExit("PAMS_DATABASE_URL missing from protected configuration")
    env = os.environ.copy()
    env.update({key: value for key, value in values.items() if value is not None})
    env["PAMS_ENVIRONMENT"] = "production"
    command = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(release / "app.py"),
        "--server.headless",
        "true",
        "--server.address",
        "127.0.0.1",
        "--server.port",
        str(args.port),
        "--browser.gatherUsageStats",
        "false",
    ]
    process = subprocess.Popen(command, cwd=release, env=env)
    Path(args.pid_file).write_text(str(process.pid), encoding="ascii")
    Path(args.attestation).write_text(
        json.dumps(
            {
                "commit": head,
                "release": str(release),
                "python_executable": sys.executable,
                "python_prefix": sys.prefix,
                "python_version": sys.version.split()[0],
                "port": args.port,
            },
            sort_keys=True,
            indent=2,
        ),
        encoding="utf-8",
    )
    return process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
