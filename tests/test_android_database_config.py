"""Tests for selecting an Android-reachable PostgreSQL endpoint."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
BUILDER_PATH = ROOT / "android" / "build_android.py"
SPEC = importlib.util.spec_from_file_location("storelimitless_android_build", BUILDER_PATH)
assert SPEC is not None and SPEC.loader is not None
BUILDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILDER)


def test_android_database_url_overrides_desktop_loopback_url():
    config = {
        "DATABASE_URL": "postgresql://desktop:secret@127.0.0.1:5432/storelimitless",
        "ANDROID_DATABASE_URL": "postgresql://mobile:secret@db.example.test:5432/storelimitless?sslmode=verify-full",
    }

    selected = BUILDER.resolve_android_database_url(config)

    assert selected == config["DATABASE_URL"]
    assert selected.startswith("postgresql://mobile:")
    assert "127.0.0.1" not in selected
    assert "ANDROID_DATABASE_URL" not in config


def test_android_database_url_can_use_a_private_or_public_non_loopback_host():
    config = {
        "DATABASE_URL": "postgresql://mobile:secret@10.20.30.40:5432/storelimitless?sslmode=require",
        "ANDROID_DATABASE_URL": "",
    }

    selected = BUILDER.resolve_android_database_url(config)

    assert selected == config["DATABASE_URL"]
    assert "ANDROID_DATABASE_URL" not in config


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://user:secret@127.0.0.1:5432/storelimitless",
        "postgresql://user:secret@localhost:5432/storelimitless",
        "postgresql://user:secret@[::1]:5432/storelimitless",
    ],
)
def test_android_rejects_loopback_database_addresses(url: str):
    config = {"DATABASE_URL": url, "ANDROID_DATABASE_URL": ""}

    with pytest.raises(SystemExit, match="ANDROID_DATABASE_URL"):
        BUILDER.resolve_android_database_url(config)


def test_android_database_url_environment_override_has_highest_priority(monkeypatch):
    config = {
        "DATABASE_URL": "postgresql://desktop:secret@127.0.0.1:5432/storelimitless",
        "ANDROID_DATABASE_URL": "postgresql://mobile:secret@old-db.example.test:5432/storelimitless",
    }
    override = "postgresql://mobile:secret@new-db.example.test:5432/storelimitless?sslmode=verify-full"
    monkeypatch.setenv("STORELIMITLESS_ANDROID_DATABASE_URL", override)

    selected = BUILDER.resolve_android_database_url(config)

    assert selected == override
    assert config["DATABASE_URL"] == override


def test_android_database_url_rejects_non_postgres_urls():
    config = {
        "DATABASE_URL": "https://db.example.test/storelimitless",
        "ANDROID_DATABASE_URL": "",
    }

    with pytest.raises(SystemExit, match="PostgreSQL"):
        BUILDER.resolve_android_database_url(config)
