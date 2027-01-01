#!/usr/bin/env python3
"""Create and manage manual StoreLimitless PostgreSQL snapshots in Supabase.

The live database is the local PostgreSQL database named storelimitless.
Backups are stored as immutable, chunked BYTEA records in the private
storelimitless_backup schema of the configured Supabase database. The
existing public schema is never dropped, truncated, or replaced.

Run:
    python scripts/backup_to_supabase.py
    python scripts/backup_to_supabase.py --list
    python scripts/backup_to_supabase.py --download 1 --output /path/to/backup.dump

The archive is a pg_dump custom-format snapshot of the local public schema.
It does not contain PostgreSQL cluster roles or server configuration.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import os
import shutil
import subprocess
import sys


def _set_lowest_script_priority() -> None:
    """Run this maintenance script at the lowest normal Linux CPU/I/O priority."""
    if sys.platform != "linux":
        return
    try:
        os.setpriority(os.PRIO_PROCESS, 0, 19)
    except OSError:
        pass
    ionice = shutil.which("ionice")
    if ionice:
        subprocess.run(
            [ionice, "-c", "3", "-p", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


_set_lowest_script_priority()

try:
    import psycopg
    from psycopg.conninfo import make_conninfo
except ImportError as exc:  # pragma: no cover - depends on runtime installation
    raise SystemExit(
        "The backup script requires psycopg. Install the project requirements "
        "inside your virtual environment first."
    ) from exc


LOCAL_DATABASE = "storelimitless"
BACKUP_SCHEMA = "storelimitless_backup"
ARCHIVES_TABLE = f"{BACKUP_SCHEMA}.archives"
CHUNKS_TABLE = f"{BACKUP_SCHEMA}.archive_chunks"
CONFIG_DEFAULT = Path.home() / ".config" / "storelimitless" / "supabase-connection.env"
PASSFILE_DEFAULT = Path.home() / ".config" / "storelimitless" / "supabase.pgpass"
CHUNK_SIZE = 4 * 1024 * 1024


def _read_env_file(path: Path) -> dict[str, str]:
    """Read simple KEY=VALUE settings without executing the file as shell code."""
    values: dict[str, str] = {}
    if not path.is_file():
        raise FileNotFoundError(
            f"Supabase connection settings were not found at {path}. "
            "Expected the existing ~/.config/storelimitless/supabase-connection.env file."
        )

    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()

        key, separator, raw_value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ValueError(
                f"Invalid setting in {path} at line {line_number}; expected KEY=VALUE."
            )

        raw_value = raw_value.strip()
        if raw_value.startswith(("'", '"')):
            parsed = shlex.split(raw_value, comments=False, posix=True)
            value = parsed[0] if parsed else ""
        else:
            value = raw_value.split("#", 1)[0].strip()
        values[key] = value

    return values


def _pick(values: dict[str, str], *keys: str, default: str | None = None) -> str | None:
    for key in keys:
        value = values.get(key)
        if value:
            return value.strip()
    return default


def _load_supabase_connection(
    config_path: Path, passfile_path: Path
) -> str:
    values = _read_env_file(config_path)

    # Explicit environment overrides are useful for one-off runs. Secrets are
    # deliberately not accepted from the settings file; libpq reads the
    # password from the separately protected .pgpass file.
    env_aliases = {
        "SUPABASE_DB_HOST": ("STORELIMITLESS_SUPABASE_DB_HOST", "SUPABASE_DB_HOST"),
        "SUPABASE_DB_PORT": ("STORELIMITLESS_SUPABASE_DB_PORT", "SUPABASE_DB_PORT"),
        "SUPABASE_DB_NAME": ("STORELIMITLESS_SUPABASE_DB_NAME", "SUPABASE_DB_NAME"),
        "SUPABASE_DB_USER": ("STORELIMITLESS_SUPABASE_DB_USER", "SUPABASE_DB_USER"),
        "SUPABASE_DB_SSLMODE": ("STORELIMITLESS_SUPABASE_SSLMODE", "SUPABASE_DB_SSLMODE"),
    }
    for canonical, aliases in env_aliases.items():
        for alias in aliases:
            if os.environ.get(alias):
                values[canonical] = os.environ[alias]
                break

    host = _pick(values, "SUPABASE_DB_HOST", "SUPABASE_HOST", "PGHOST", "host")
    port = _pick(values, "SUPABASE_DB_PORT", "SUPABASE_PORT", "PGPORT", "port", default="5432")
    dbname = _pick(
        values,
        "SUPABASE_DB_NAME",
        "SUPABASE_DB_DATABASE",
        "SUPABASE_DATABASE",
        "PGDATABASE",
        "dbname",
        "database",
    )
    user = _pick(values, "SUPABASE_DB_USER", "SUPABASE_USER", "PGUSER", "user")
    sslmode = _pick(
        values, "SUPABASE_DB_SSLMODE", "SUPABASE_SSLMODE", "PGSSLMODE", "sslmode",
        default="require",
    )

    missing = [
        name for name, value in (
            ("host", host), ("database", dbname), ("user", user)
        ) if not value
    ]
    if missing:
        raise ValueError(
            "The Supabase connection file is missing: "
            + ", ".join(missing)
            + ". Expected host, database, and user settings."
        )
    try:
        port_number = int(port or "5432")
    except ValueError as exc:
        raise ValueError("The Supabase database port must be an integer.") from exc
    if not 1 <= port_number <= 65535:
        raise ValueError("The Supabase database port must be between 1 and 65535.")

    if not passfile_path.is_file():
        raise FileNotFoundError(
            f"Supabase password file was not found at {passfile_path}."
        )
    if os.name == "posix":
        mode = stat.S_IMODE(passfile_path.stat().st_mode)
        if mode & 0o077:
            raise PermissionError(
                f"{passfile_path} must not be accessible by group or others. "
                f"Run: chmod 600 {shlex.quote(str(passfile_path))}"
            )

    return make_conninfo(
        host=host,
        port=port_number,
        dbname=dbname,
        user=user,
        sslmode=sslmode,
        connect_timeout=20,
        application_name="storelimitless-manual-backup",
        passfile=str(passfile_path),
    )


def _run_local_pg_dump(archive_path: Path) -> str:
    """Dump the local primary DB through the postgres OS account (peer auth)."""
    for binary in ("sudo", "pg_dump", "psql"):
        if shutil.which(binary) is None:
            raise RuntimeError(f"Required command not found in PATH: {binary}")

    # Authenticate sudo visibly before capturing the pg_dump output stream.
    subprocess.run(["sudo", "-v"], check=True)

    version_result = subprocess.run(
        [
            "sudo", "-u", "postgres", "psql",
            "-X", "-q", "-A", "-t", "-w",
            "--dbname", LOCAL_DATABASE,
            "--command", "SHOW server_version",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    server_version = version_result.stdout.strip()

    command = [
        "sudo", "-u", "postgres", "pg_dump",
        "--no-password",
        "--format=custom",
        "--compress=6",
        "--schema=public",
        "--no-owner",
        "--no-acl",
        f"--dbname={LOCAL_DATABASE}",
    ]
    with archive_path.open("wb") as output:
        os.chmod(archive_path, 0o600)
        result = subprocess.run(command, stdout=output, check=False)
    if result.returncode:
        raise RuntimeError(
            f"pg_dump failed with exit code {result.returncode}; "
            "the local database was not uploaded."
        )
    if archive_path.stat().st_size == 0:
        raise RuntimeError("pg_dump produced an empty archive; refusing to upload it.")

    return server_version


def _fingerprint(path: Path) -> tuple[int, str, int]:
    digest = hashlib.sha256()
    size = 0
    chunk_count = 0
    with path.open("rb") as source:
        while True:
            block = source.read(CHUNK_SIZE)
            if not block:
                break
            digest.update(block)
            size += len(block)
            chunk_count += 1
    return size, digest.hexdigest(), chunk_count


def _ensure_backup_storage(connection: psycopg.Connection[Any]) -> None:
    connection.execute(f"CREATE SCHEMA IF NOT EXISTS {BACKUP_SCHEMA}")
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {ARCHIVES_TABLE} (
            backup_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            source_database TEXT NOT NULL,
            source_server_version TEXT NOT NULL,
            archive_format TEXT NOT NULL
                CHECK (archive_format = 'pg_dump custom'),
            archive_size BIGINT NOT NULL CHECK (archive_size > 0),
            archive_sha256 TEXT NOT NULL
                CHECK (archive_sha256 ~ '^[0-9a-f]{{64}}$'),
            chunk_size INTEGER NOT NULL CHECK (chunk_size > 0),
            chunk_count INTEGER NOT NULL CHECK (chunk_count > 0),
            note TEXT
        )
        """
    )
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {CHUNKS_TABLE} (
            backup_id BIGINT NOT NULL
                REFERENCES {ARCHIVES_TABLE}(backup_id) ON DELETE CASCADE,
            chunk_index INTEGER NOT NULL CHECK (chunk_index >= 0),
            chunk_data BYTEA NOT NULL,
            PRIMARY KEY (backup_id, chunk_index)
        )
        """
    )
    # Backups are private. Only the configured database owner/backup role
    # should be able to see this schema or read its contents.
    connection.execute(f"REVOKE ALL ON SCHEMA {BACKUP_SCHEMA} FROM PUBLIC")
    connection.execute(
        f"REVOKE ALL ON ALL TABLES IN SCHEMA {BACKUP_SCHEMA} FROM PUBLIC"
    )
    connection.execute(
        f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {BACKUP_SCHEMA} FROM PUBLIC"
    )


def _upload_archive(
    connection: psycopg.Connection[Any],
    archive_path: Path,
    server_version: str,
    note: str | None,
) -> tuple[int, int, str, int]:
    size, sha256, chunk_count = _fingerprint(archive_path)
    with connection.cursor() as cursor:
        _ensure_backup_storage(connection)
        cursor.execute(
            f"""
            INSERT INTO {ARCHIVES_TABLE} (
                source_database, source_server_version, archive_format,
                archive_size, archive_sha256, chunk_size, chunk_count, note
            )
            VALUES (%s, %s, 'pg_dump custom', %s, %s, %s, %s, %s)
            RETURNING backup_id
            """,
            (
                LOCAL_DATABASE,
                server_version,
                size,
                sha256,
                CHUNK_SIZE,
                chunk_count,
                note,
            ),
        )
        backup_id = int(cursor.fetchone()[0])

        with archive_path.open("rb") as source:
            for chunk_index in range(chunk_count):
                chunk = source.read(CHUNK_SIZE)
                if not chunk:
                    raise RuntimeError("The local archive changed while it was being uploaded.")
                cursor.execute(
                    f"""
                    INSERT INTO {CHUNKS_TABLE} (backup_id, chunk_index, chunk_data)
                    VALUES (%s, %s, %s)
                    """,
                    (backup_id, chunk_index, chunk),
                )
            if source.read(1):
                raise RuntimeError("The local archive grew while it was being uploaded.")

    return backup_id, size, sha256, chunk_count


def _format_size(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{amount:.1f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= 1024
    return f"{value} B"


def _list_backups(connection: psycopg.Connection[Any]) -> None:
    exists = connection.execute(
        "SELECT to_regclass(%s)",
        (f"{BACKUP_SCHEMA}.archives",),
    ).fetchone()[0]
    if exists is None:
        print("No Supabase backup archive has been created yet.")
        return

    rows = connection.execute(
        f"""
        SELECT backup_id, created_at, source_database, source_server_version,
               archive_size, archive_sha256, chunk_count, note
        FROM {ARCHIVES_TABLE}
        ORDER BY backup_id DESC
        """
    ).fetchall()
    if not rows:
        print("No Supabase backups found.")
        return

    print("ID   CREATED (UTC)              DATABASE       SIZE       CHUNKS  SHA256")
    for row in rows:
        backup_id, created_at, database, version, size, digest, chunks, note = row
        created = created_at.strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"{backup_id:<4} {created:<25} {database:<14} "
            f"{_format_size(size):<10} {chunks:<7} {digest}"
        )
        print(f"     PostgreSQL {version}" + (f" | {note}" if note else ""))


def _download_backup(
    connection: psycopg.Connection[Any], backup_id: int, output_path: Path
) -> None:
    output_path = output_path.expanduser().resolve()
    if output_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing file: {output_path}")
    if not output_path.parent.is_dir():
        raise FileNotFoundError(f"Output directory does not exist: {output_path.parent}")

    metadata = connection.execute(
        f"""
        SELECT archive_size, archive_sha256, chunk_count
        FROM {ARCHIVES_TABLE}
        WHERE backup_id = %s
        """,
        (backup_id,),
    ).fetchone()
    if metadata is None:
        raise ValueError(f"Supabase backup ID {backup_id} does not exist.")

    expected_size, expected_sha256, expected_chunks = metadata
    digest = hashlib.sha256()
    written = 0
    seen_chunks = 0
    created_output = False
    try:
        # Exclusive creation prevents accidentally overwriting another backup.
        output_file = output_path.open("xb")
        created_output = True
        with output_file as output:
            os.chmod(output_path, 0o600)
            with connection.cursor(name=f"backup_download_{os.getpid()}") as cursor:
                cursor.execute(
                    f"""
                    SELECT chunk_index, chunk_data
                    FROM {CHUNKS_TABLE}
                    WHERE backup_id = %s
                    ORDER BY chunk_index
                    """,
                    (backup_id,),
                )
                while True:
                    rows = cursor.fetchmany(1)
                    if not rows:
                        break
                    chunk_index, chunk_data = rows[0]
                    if chunk_index != seen_chunks:
                        raise RuntimeError(
                            f"Backup {backup_id} is missing chunk {seen_chunks}."
                        )
                    output.write(chunk_data)
                    digest.update(chunk_data)
                    written += len(chunk_data)
                    seen_chunks += 1

        if seen_chunks != expected_chunks:
            raise RuntimeError(
                f"Backup {backup_id} has {seen_chunks} chunks; expected {expected_chunks}."
            )
        if written != expected_size:
            raise RuntimeError(
                f"Backup {backup_id} has {written} bytes; expected {expected_size}."
            )
        if digest.hexdigest() != expected_sha256:
            raise RuntimeError(
                f"Backup {backup_id} failed SHA-256 verification; the output was removed."
            )
    except Exception:
        if created_output:
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    print(
        f"Downloaded backup {backup_id} to {output_path} "
        f"({_format_size(written)}; SHA-256 verified)."
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create a manual StoreLimitless PostgreSQL backup in Supabase."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("STORELIMITLESS_SUPABASE_CONFIG", CONFIG_DEFAULT)),
        help=f"Supabase connection settings file (default: {CONFIG_DEFAULT})",
    )
    parser.add_argument(
        "--passfile",
        type=Path,
        default=Path(os.environ.get("STORELIMITLESS_SUPABASE_PGPASSFILE", PASSFILE_DEFAULT)),
        help=f"libpq password file (default: {PASSFILE_DEFAULT})",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="List backups already stored in Supabase.")
    mode.add_argument("--download", type=int, metavar="BACKUP_ID", help="Download one stored archive.")
    parser.add_argument(
        "--output",
        type=Path,
        help="New output path for --download. Existing files are never overwritten.",
    )
    parser.add_argument(
        "--note",
        help="Optional note attached to a new backup (maximum 500 characters).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.download is not None and args.output is None:
        parser.error("--download requires --output.")
    if args.download is None and args.output is not None:
        parser.error("--output is only valid with --download.")
    if args.note and (args.list or args.download is not None):
        parser.error("--note can only be used when creating a backup.")
    if args.note and len(args.note) > 500:
        parser.error("--note must be 500 characters or fewer.")

    conninfo = _load_supabase_connection(args.config.expanduser(), args.passfile.expanduser())

    try:
        with psycopg.connect(conninfo) as connection:
            if args.list:
                _list_backups(connection)
                return 0
            if args.download is not None:
                _download_backup(connection, args.download, args.output)
                return 0

        with tempfile.TemporaryDirectory(prefix="storelimitless-supabase-backup-") as temp_dir:
            archive_path = Path(temp_dir) / "storelimitless-public.dump"
            print("Dumping local PostgreSQL database 'storelimitless'...")
            server_version = _run_local_pg_dump(archive_path)
            size, digest, chunks = _fingerprint(archive_path)
            print(
                f"Local snapshot ready: {_format_size(size)}, {chunks} chunk(s), "
                f"SHA-256 {digest}"
            )

            with psycopg.connect(conninfo) as connection:
                backup_id, uploaded_size, uploaded_sha, uploaded_chunks = _upload_archive(
                    connection, archive_path, server_version, args.note
                )

        print(
            f"Backup {backup_id} uploaded to Supabase successfully: "
            f"{_format_size(uploaded_size)}, {uploaded_chunks} chunk(s), "
            f"SHA-256 {uploaded_sha}"
        )
        print("The existing Supabase public schema and its application data were not modified.")
        return 0
    except (OSError, ValueError, RuntimeError, psycopg.Error) as exc:
        print(f"Backup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
