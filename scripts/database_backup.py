"""Local PAMS backups. The production entry point has no restore operation."""

import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

import psycopg
from dotenv import dotenv_values
from psycopg import sql

from database.preflight import ALL_TABLES
from pams.application.send_daily_report import EmailEnvelope
from pams.delivery import (
    MicrosoftGraphAuthenticator,
    MicrosoftGraphEmailTransport,
    ResendEmailTransport,
    SMTPEmailTransport,
)

TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")
CONTROL = Path.home() / "Library/Application Support/PAMS"
ROOT = CONTROL / "backups"
IMAGE = (
    "postgres@sha256:1eff563f6c868b9b433566e9f3cf6e5c79fbd3b95bf70ec7277d376cdbfc50d7"
)
NAME = re.compile(r"pams-\d{8}T\d{6}\.\d{6}\+0800")
ARCHIVE = "pams.dump"
METADATA = "catalog.json"
MANIFEST = "manifest.json"


class BackupError(Exception):
    """A failure category safe for notification."""


def private_root() -> None:
    ROOT.mkdir(mode=0o700, exist_ok=True)
    if ROOT.is_symlink() or ROOT.stat().st_mode & 0o777 != 0o700:
        raise BackupError("Unsafe backup directory permissions")


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def docker(*args: str) -> list[str]:
    executable = (
        shutil.which("docker")
        or "/Applications/Docker.app/Contents/Resources/bin/docker"
    )
    return [
        executable,
        "--host",
        f"unix://{Path.home()}/.docker/run/docker.sock",
        *args,
    ]


class Tools:
    def __init__(self, dump: list[str], restore: list[str]) -> None:
        self.dump = dump
        self.restore = restore

    def version(self) -> str:
        result = (
            subprocess.run(
                [*self.dump, "pg_dump", "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=True,
                timeout=30,
            )
            .stdout.decode()
            .strip()
        )
        if not re.fullmatch(r"pg_dump \(PostgreSQL\) 17\.\d+[^\r\n]*", result):
            raise BackupError("pg_dump 17.x is required")
        return result

    def write(
        self, destination: Path, conn: dict, snapshot: str, tables: list[str]
    ) -> None:
        args = [
            "-h",
            conn["host"],
            "-p",
            str(conn["port"]),
            "-U",
            conn["user"],
            "-d",
            conn["dbname"],
            "--format=custom",
            "--strict-names",
            "--lock-wait-timeout=5s",
            f"--snapshot={snapshot}",
            *(f"--table=public.{table}" for table in tables),
        ]
        password = conn["password"]
        if "\n" in password or "\r" in password:
            raise BackupError("Unsupported password format")
        with destination.open("xb") as out:
            subprocess.run(
                [
                    *self.dump,
                    "sh",
                    "-c",
                    'IFS= read -r PGPASSWORD && export PGPASSWORD && exec pg_dump "$@"',
                    "pg_dump",
                    *args,
                ],
                input=password.encode() + b"\n",
                stdout=out,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=600,
            )

    def verify(self, archive: Path, tables: list[str]) -> None:
        with archive.open("rb") as source:
            toc = subprocess.run(
                [*self.restore, "pg_restore", "--list"],
                stdin=source,
                capture_output=True,
                check=True,
                timeout=120,
            ).stdout.decode()
            for kind in ("TABLE", "TABLE DATA"):
                found = re.findall(rf"(?m)^\d+; \d+ \d+ {kind} public (\w+) .+$", toc)
                if sorted(found) != tables:
                    raise BackupError(f"Archive {kind} coverage differs from snapshot")
            source.seek(0)
            subprocess.run(
                [*self.restore, "pg_restore", "--file=/dev/null"],
                stdin=source,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=600,
            )


def production_tools() -> Tools:
    return Tools(
        docker(
            "run",
            "--rm",
            "--pull=never",
            "-i",
            "-e",
            "PGSSLMODE=require",
            "-e",
            "PGCONNECT_TIMEOUT=15",
            IMAGE,
        ),
        docker("run", "--rm", "--pull=never", "-i", "--network", "none", IMAGE),
    )


def production_settings() -> dict:
    path = Path.home() / "Library/LaunchAgents/com.stephen.pams.plist"
    actual = plistlib.loads(path.read_bytes())
    launcher = Path(actual["ProgramArguments"][1])
    match = re.search(
        r"load_dotenv\((['\"])(.*?)\1, override=False\)", launcher.read_text()
    )
    if not match:
        raise BackupError("External production configuration unavailable")
    settings = dotenv_values(match[2])
    report = Path.home() / "Library/LaunchAgents/com.stephen.pams-daily-report.plist"
    overrides = plistlib.loads(report.read_bytes()).get("EnvironmentVariables", {})
    settings.update(
        {
            key: value
            for key, value in overrides.items()
            if key.startswith(
                ("PAMS_EMAIL_", "PAMS_SMTP_", "PAMS_RESEND_", "PAMS_MICROSOFT_")
            )
        }
    )
    return settings


def production_connection(settings: dict) -> dict:
    url = urlsplit(settings["PAMS_DATABASE_URL"])
    if (
        url.scheme not in {"postgresql", "postgres"}
        or not url.hostname
        or not url.hostname.endswith(".pooler.supabase.com")
        or url.port != 5432
        or url.path != "/postgres"
        or not url.username
        or not url.password
    ):
        raise BackupError("Expected Supabase Session Pooler on port 5432")
    return dict(
        host=url.hostname,
        port=5432,
        dbname="postgres",
        user=unquote(url.username),
        password=unquote(url.password),
        sslmode="require",
        connect_timeout=15,
    )


def catalog(connection: psycopg.Connection, tables: list[str]) -> dict:
    scoped = {
        "tables": """SELECT relname,pg_get_userbyid(relowner),relrowsecurity,relforcerowsecurity,relacl
            FROM pg_class WHERE relnamespace='public'::regnamespace AND relname=ANY(%s) ORDER BY 1""",
        "policies": """SELECT * FROM pg_policies WHERE schemaname='public' AND tablename=ANY(%s)
            ORDER BY tablename,policyname""",
        "column_acl": """SELECT c.relname,a.attname,a.attacl FROM pg_attribute a JOIN pg_class c
            ON c.oid=a.attrelid WHERE c.relnamespace='public'::regnamespace AND c.relname=ANY(%s)
            AND a.attacl IS NOT NULL ORDER BY 1,2""",
        "constraints": """SELECT c.relname,k.conname,pg_get_constraintdef(k.oid)
            FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
            WHERE c.relnamespace='public'::regnamespace AND c.relname=ANY(%s) ORDER BY 1,2""",
        "indexes": """SELECT tablename,indexname,indexdef FROM pg_indexes
            WHERE schemaname='public' AND tablename=ANY(%s) ORDER BY 1,2""",
    }
    result = {
        key: connection.execute(query, (tables,)).fetchall()
        for key, query in scoped.items()
    }
    extra = {
        "database_acl": "SELECT datname,pg_get_userbyid(datdba),datacl FROM pg_database WHERE datname=current_database()",
        "schema_acl": "SELECT nspname,pg_get_userbyid(nspowner),nspacl FROM pg_namespace WHERE nspname='public'",
        "default_acl": """SELECT pg_get_userbyid(defaclrole),defaclnamespace::regnamespace::text,
            defaclobjtype,defaclacl FROM pg_default_acl WHERE defaclnamespace IN (0,'public'::regnamespace)
            ORDER BY 1,2,3""",
        "sequences": """SELECT relname,pg_get_userbyid(relowner),relacl FROM pg_class
            WHERE relnamespace='public'::regnamespace AND relkind='S' ORDER BY 1""",
    }
    result.update(
        {key: connection.execute(query).fetchall() for key, query in extra.items()}
    )
    if result["sequences"]:
        raise BackupError("Unexpected public sequences require backup scope review")
    return result


def create_backup(root: Path, connection_args: dict, tools: Tools) -> Path:
    started = datetime.now(TAIPEI)
    final = root / started.strftime("pams-%Y%m%dT%H%M%S.%f%z")
    tables = sorted(ALL_TABLES)
    with tempfile.TemporaryDirectory(prefix=".pending-", dir=root) as temporary:
        pending = Path(temporary)
        archive = pending / ARCHIVE
        version = tools.version()
        with psycopg.connect(**connection_args, autocommit=True) as conn:
            conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if conn.execute("SHOW transaction_read_only").fetchone() != ("on",):
                raise BackupError("Read-only transaction unavailable")
            snapshot, at = conn.execute(
                "SELECT pg_export_snapshot(), statement_timestamp()"
            ).fetchone()
            found = conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1"
            ).fetchall()
            if [row[0] for row in found] != tables:
                raise BackupError("Public table inventory changed; review backup scope")
            server = conn.execute("SHOW server_version").fetchone()[0]
            if not server.startswith("17."):
                raise BackupError("Source PostgreSQL 17.x is required")
            schema = conn.execute(
                "SELECT max(version) FROM public.schema_version"
            ).fetchone()[0]
            counts = {
                table: conn.execute(
                    sql.SQL("SELECT count(*) FROM public.{}").format(
                        sql.Identifier(table)
                    )
                ).fetchone()[0]
                for table in tables
            }
            summary = conn.execute(
                """SELECT
                (SELECT max(snapshot_date) FROM public.daily_snapshots),
                (SELECT max(snapshot_date) FROM public.annual_pnl_snapshots)"""
            ).fetchone()
            (pending / METADATA).write_text(
                json.dumps(catalog(conn, tables), default=str), encoding="utf-8"
            )
            tools.write(archive, connection_args, snapshot, tables)
            conn.execute("ROLLBACK")
        tools.verify(archive, tables)
        manifest = dict(
            format=1,
            backup_time=started.isoformat(),
            snapshot_time=at.astimezone(TAIPEI).isoformat(),
            postgresql_version=server,
            pg_dump=version,
            schema_version=schema,
            table_count=len(tables),
            table_counts=counts,
            transaction_count=counts["transactions"],
            latest_daily_snapshot=summary[0],
            latest_annual_pnl_snapshot=summary[1],
            file_size=archive.stat().st_size,
            sha256=digest(archive),
            catalog_sha256=digest(pending / METADATA),
            verification_result="PASS",
        )
        (pending / MANIFEST).write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        for file in pending.iterdir():
            file.chmod(0o600)
        pending.rename(final)
    return final


def validated(path: Path) -> dict:
    if (
        not NAME.fullmatch(path.name)
        or path.is_symlink()
        or not path.is_dir()
        or path.stat().st_mode & 0o777 != 0o700
    ):
        raise BackupError("Invalid backup directory")
    if {item.name for item in path.iterdir()} != {ARCHIVE, MANIFEST, METADATA}:
        raise BackupError("Backup artifacts do not match the managed format")
    for file in path.iterdir():
        if (
            file.is_symlink()
            or not file.is_file()
            or file.stat().st_mode & 0o777 != 0o600
        ):
            raise BackupError("Unsafe backup artifact permissions")
    manifest = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
    archive = path / ARCHIVE
    if (
        manifest["format"] != 1
        or manifest["verification_result"] != "PASS"
        or datetime.fromisoformat(manifest["backup_time"]).strftime(
            "pams-%Y%m%dT%H%M%S.%f%z"
        )
        != path.name
        or archive.stat().st_size != manifest["file_size"]
        or manifest["sha256"] != digest(archive)
        or manifest["catalog_sha256"] != digest(path / METADATA)
    ):
        raise BackupError("Backup integrity check failed")
    return manifest


def valid_backups(root: Path) -> list[tuple[Path, dict]]:
    result = []
    for path in sorted(root.iterdir(), reverse=True):
        try:
            result.append((path, validated(path)))
        except (BackupError, OSError, ValueError, KeyError, TypeError):
            continue
    return result


def retain(root: Path, today: date) -> None:
    month = today.year * 12 + today.month
    daily_cutoff = today - timedelta(days=29)
    saved_months = set()
    for path, manifest in valid_backups(root):
        day = datetime.fromisoformat(manifest["backup_time"]).date()
        bucket = day.year * 12 + day.month
        monthly = month - 11 <= bucket <= month and bucket not in saved_months
        if monthly:
            saved_months.add(bucket)
        if day < daily_cutoff and not monthly:
            shutil.rmtree(path)


def notify_once(root: Path, today: date, send: Callable[[], None]) -> None:
    marker = root / f".warning-{today.isoformat()}"
    # Reserve before delivery so a timeout cannot cause a duplicate.
    try:
        descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    os.close(descriptor)
    send()


def send_warning(settings: dict, release: Path) -> None:
    transport_name = settings.get("PAMS_EMAIL_TRANSPORT", "resend")
    if transport_name == "resend":
        transport = ResendEmailTransport(settings["PAMS_RESEND_API_KEY"])
    elif transport_name == "smtp":
        transport = SMTPEmailTransport(
            settings["PAMS_SMTP_HOST"],
            int(settings.get("PAMS_SMTP_PORT", 587)),
            settings["PAMS_SMTP_USERNAME"],
            settings["PAMS_SMTP_PASSWORD"],
        )
    elif transport_name == "microsoft_graph":
        cache = release / settings.get(
            "PAMS_MICROSOFT_TOKEN_CACHE", "data/msal_token_cache.json"
        )
        transport = MicrosoftGraphEmailTransport(
            MicrosoftGraphAuthenticator(
                settings["PAMS_MICROSOFT_CLIENT_ID"],
                settings.get("PAMS_MICROSOFT_TENANT", "consumers"),
                cache,
            )
        )
    else:
        raise BackupError("Unknown email transport")
    message = "A scheduled PAMS database backup did not complete. Check the local PAMS backup log."
    transport.send(
        EmailEnvelope(
            settings["PAMS_EMAIL_FROM"],
            settings["PAMS_EMAIL_TO"],
            "PAMS backup needs attention",
            message,
            f"<p>{message}</p>",
        )
    )


def report_idle() -> bool:
    result = subprocess.run(
        ["launchctl", "print", f"gui/{os.getuid()}/com.stephen.pams-daily-report"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
        check=False,
    )
    return result.returncode == 0 and b"\n\tstate = not running\n" in result.stdout


def scheduled_backup(release: Path) -> None:
    lock = CONTROL / ".update.lock"
    for attempt in range(4):
        try:
            lock.mkdir()
        except FileExistsError:
            pass
        else:
            try:
                if report_idle():
                    settings = production_settings()
                    directory = create_backup(
                        ROOT, production_connection(settings), production_tools()
                    )
                    validated(directory)
                    retain(ROOT, datetime.now(TAIPEI).date())
                    print(f"PASS {directory.name}", flush=True)
                    return
            finally:
                lock.rmdir()
        if attempt < 3:
            time.sleep(300)
    raise BackupError("Backup deferred: report or deployment still active")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "status", "list", "verify"))
    parser.add_argument("backup", nargs="?")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if sys.platform != "darwin":
            raise BackupError("Production backup commands are for Mac mini")
        private_root()
        if args.action == "run":
            scheduled_backup(Path(__file__).resolve().parents[1])
        elif args.action == "verify":
            if not args.backup or not NAME.fullmatch(args.backup):
                raise BackupError("Supply a backup directory name from list")
            path = ROOT / args.backup
            manifest = validated(path)
            production_tools().verify(path / ARCHIVE, sorted(manifest["table_counts"]))
            print(f"PASS {path.name}")
        else:
            entries = valid_backups(ROOT)
            if args.action == "status":
                if entries:
                    print(entries[0][0].name, json.dumps(entries[0][1], indent=2))
                else:
                    print("No valid backup")
            else:
                for path, _ in entries:
                    print(path.name)
    except Exception as error:
        print(
            f"{datetime.now(TAIPEI).isoformat()} FAIL: "
            f"{str(error) if isinstance(error, BackupError) else type(error).__name__}",
            file=sys.stderr,
        )
        if (
            args.action == "run"
            and ROOT.is_dir()
            and not ROOT.is_symlink()
            and ROOT.stat().st_mode & 0o777 == 0o700
        ):
            try:
                notify_once(
                    ROOT,
                    datetime.now(TAIPEI).date(),
                    lambda: send_warning(
                        production_settings(), Path(__file__).resolve().parents[1]
                    ),
                )
            except Exception:
                print("Backup warning could not be delivered", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
