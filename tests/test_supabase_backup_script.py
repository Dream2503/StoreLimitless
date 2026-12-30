"""Regression tests for manual Supabase PostgreSQL backups."""

from __future__ import annotations

from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict

from scripts import backup_to_supabase


def test_read_env_file_supports_export_and_quoted_values(tmp_path: Path):
    config = tmp_path / "supabase-connection.env"
    config.write_text(
        "export SUPABASE_DB_HOST='db.example.supabase.co'\n"
        'SUPABASE_DB_PORT="5432"\n'
        "SUPABASE_DB_NAME=postgres\n"
        "SUPABASE_DB_USER=postgres\n",
        encoding="utf-8",
    )

    assert backup_to_supabase._read_env_file(config) == {
        "SUPABASE_DB_HOST": "db.example.supabase.co",
        "SUPABASE_DB_PORT": "5432",
        "SUPABASE_DB_NAME": "postgres",
        "SUPABASE_DB_USER": "postgres",
    }


def test_load_supabase_connection_uses_secure_passfile(tmp_path: Path, monkeypatch):
    config = tmp_path / "supabase-connection.env"
    config.write_text(
        "SUPABASE_DB_HOST=aws-1-ap-northeast-1.pooler.supabase.com\n"
        "SUPABASE_DB_PORT=5432\n"
        "SUPABASE_DB_NAME=postgres\n"
        "SUPABASE_DB_USER=postgres\n",
        encoding="utf-8",
    )
    passfile = tmp_path / "supabase.pgpass"
    passfile.write_text("placeholder", encoding="utf-8")
    passfile.chmod(0o600)

    for key in (
        "STORELIMITLESS_SUPABASE_DB_HOST",
        "SUPABASE_DB_HOST",
        "STORELIMITLESS_SUPABASE_DB_PORT",
        "SUPABASE_DB_PORT",
        "STORELIMITLESS_SUPABASE_DB_NAME",
        "SUPABASE_DB_NAME",
        "STORELIMITLESS_SUPABASE_DB_USER",
        "SUPABASE_DB_USER",
        "STORELIMITLESS_SUPABASE_SSLMODE",
        "SUPABASE_DB_SSLMODE",
    ):
        monkeypatch.delenv(key, raising=False)

    conninfo = backup_to_supabase._load_supabase_connection(config, passfile)
    parsed = conninfo_to_dict(conninfo)

    assert parsed["host"] == "aws-1-ap-northeast-1.pooler.supabase.com"
    assert parsed["port"] == "5432"
    assert parsed["dbname"] == "postgres"
    assert parsed["user"] == "postgres"
    assert parsed["sslmode"] == "require"
    assert parsed["passfile"] == str(passfile)
    assert "placeholder" not in conninfo


def test_load_supabase_connection_applies_explicit_environment_overrides(
    tmp_path: Path, monkeypatch
):
    config = tmp_path / "supabase-connection.env"
    config.write_text(
        "SUPABASE_DB_HOST=old.example.supabase.co\n"
        "SUPABASE_DB_PORT=5432\n"
        "SUPABASE_DB_NAME=postgres\n"
        "SUPABASE_DB_USER=postgres\n",
        encoding="utf-8",
    )
    passfile = tmp_path / "supabase.pgpass"
    passfile.write_text("placeholder", encoding="utf-8")
    passfile.chmod(0o600)
    monkeypatch.setenv("STORELIMITLESS_SUPABASE_DB_HOST", "override.example.supabase.co")

    conninfo = backup_to_supabase._load_supabase_connection(config, passfile)
    assert conninfo_to_dict(conninfo)["host"] == "override.example.supabase.co"


def test_download_never_removes_or_overwrites_an_existing_file(tmp_path: Path):
    existing = tmp_path / "important.dump"
    existing.write_bytes(b"keep this file")

    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        backup_to_supabase._download_backup(None, 123, existing)

    assert existing.read_bytes() == b"keep this file"


def test_format_size_uses_binary_units():
    assert backup_to_supabase._format_size(1024) == "1.0 KiB"
    assert backup_to_supabase._format_size(5 * 1024 * 1024) == "5.0 MiB"
