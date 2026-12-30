"""Regression checks for the shared VM database used by both Android API modes."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "storelimitless_android_build", ROOT / "android" / "build_android.py"
)
assert SPEC is not None and SPEC.loader is not None
BUILDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILDER)


def test_android_builder_loads_the_single_shared_database_url(tmp_path, monkeypatch):
    env_file = tmp_path / "env.py"
    env_file.write_text(
        'DATABASE_URL = "postgresql://storelimitless:secret@db.example.test:5432/storelimitless?sslmode=verify-full"\n'
        'SECRET_KEY = "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"\n'
        'DISCORD_TOKEN = "discord-token"\n'
        'DISCORD_FILE_DUMP_IDS = [123456789]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(BUILDER, "ENV_FILE", env_file)
    config = BUILDER.load_environment()
    assert config["DATABASE_URL"].startswith("postgresql://storelimitless:secret@db.example.test")
    assert len(config["SECRET_KEY"]) >= 32


def test_android_build_rewrites_loopback_to_vm_public_ip_and_preserves_credentials(tmp_path, monkeypatch):
    env_file = tmp_path / "env.py"
    env_file.write_text(
        'DATABASE_URL = "postgresql://storelimitless_app:p%3B%27@127.0.0.1:5432/storelimitless?sslmode=require"\n'
        'SECRET_KEY = "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"\n'
        'DISCORD_TOKEN = "discord-token"\n'
        'DISCORD_FILE_DUMP_IDS = [123456789]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(BUILDER, "ENV_FILE", env_file)

    config = BUILDER.load_environment()

    assert config["DATABASE_URL"] == (
        "postgresql://storelimitless_app:p%3B%27@129.203.43.21:5432/"
        "storelimitless?sslmode=require"
    )
    assert BUILDER.validate_android_database_url(config["DATABASE_URL"]) == ("129.203.43.21", 5432)


def test_android_uses_exact_configured_vm_public_ip_without_rewriting(tmp_path, monkeypatch):
    env_file = tmp_path / "env.py"
    database_url = (
        "postgresql://storelimitless_app:p%3B%27@129.203.43.21:5432/"
        "storelimitless?sslmode=require"
    )
    env_file.write_text(
        f'DATABASE_URL = "{database_url}"\\n'
        'SECRET_KEY = "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"\\n'
        'DISCORD_TOKEN = "discord-token"\\n'
        'DISCORD_FILE_DUMP_IDS = [123456789]\\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(BUILDER, "ENV_FILE", env_file)
    config = BUILDER.load_environment()
    assert config["DATABASE_URL"] == database_url
    assert BUILDER.validate_android_database_url(config["DATABASE_URL"]) == ("129.203.43.21", 5432)


def test_android_build_keeps_existing_non_loopback_database_host(tmp_path, monkeypatch):
    env_file = tmp_path / "env.py"
    env_file.write_text(
        'DATABASE_URL = "postgresql://storelimitless:secret@db.example.test:5440/storelimitless?sslmode=verify-full"\n'
        'SECRET_KEY = "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"\n'
        'DISCORD_TOKEN = "discord-token"\n'
        'DISCORD_FILE_DUMP_IDS = [123456789]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(BUILDER, "ENV_FILE", env_file)
    config = BUILDER.load_environment()
    assert config["DATABASE_URL"] == (
        "postgresql://storelimitless:secret@db.example.test:5440/storelimitless?sslmode=verify-full"
    )



@pytest.mark.parametrize("url", [
    "postgresql://user:password@localhost:5432/storelimitless",
    "postgresql://user:password@127.0.0.1:5432/storelimitless",
    "postgresql://user:password@[::1]:5432/storelimitless",
])
def test_android_database_url_rejects_device_loopback(url):
    with pytest.raises(SystemExit, match="means the phone itself"):
        BUILDER.validate_android_database_url(url)


def test_android_database_url_accepts_vm_host():
    host, port = BUILDER.validate_android_database_url(
        "postgresql://user:password@db.example.test:5432/storelimitless?sslmode=verify-full"
    )
    assert host == "db.example.test"
    assert port == 5432


def test_android_apk_validator_requires_shared_database_and_signing_key():
    with pytest.raises(SystemExit, match="missing its bundled PostgreSQL DATABASE_URL"):
        BUILDER.validate_bundled_android_config(
            {"SECRET_KEY": "s" * 40}, {"assets/runtime/mobile-env.json"}
        )
    with pytest.raises(SystemExit, match="missing its bundled SECRET_KEY"):
        BUILDER.validate_bundled_android_config(
            {"DATABASE_URL": "postgresql://user:password@db.example.test/storelimitless"},
            {"assets/runtime/mobile-env.json"},
        )
