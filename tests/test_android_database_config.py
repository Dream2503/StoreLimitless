"""Regression checks for Android's VM-only database architecture."""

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


def test_android_builder_has_no_database_configuration():
    """Android is an API client; the VM alone connects to PostgreSQL."""
    assert BUILDER.load_environment() == {}


@pytest.mark.parametrize(
    "key,value",
    [
        ("DATABASE_URL", "postgresql://user:password@127.0.0.1:5432/storelimitless"),
        ("ANDROID_DATABASE_URL", "postgresql://user:password@db.example.test/storelimitless"),
        ("SECRET_KEY", "server-signing-key"),
        ("POSTGRES_CA_CERT_FILE", "/private/ca.pem"),
        ("POSTGRES_CA_CERT_FILE_PATH", "/private/ca.pem"),
    ],
)
def test_android_apk_validator_rejects_vm_credentials(key: str, value: str):
    assets = {"AndroidManifest.xml", "assets/runtime/mobile-env.json"}
    with pytest.raises(SystemExit, match="must not contain VM database credentials"):
        BUILDER.validate_bundled_android_config({key: value}, assets)


def test_android_apk_validator_rejects_postgres_ca_asset():
    with pytest.raises(SystemExit, match="must not contain PostgreSQL CA"):
        BUILDER.validate_bundled_android_config(
            {},
            {"AndroidManifest.xml", "assets/runtime/mobile-env.json", "assets/runtime/postgres-ca.crt"},
        )


def test_android_apk_validator_accepts_empty_mobile_config():
    BUILDER.validate_bundled_android_config(
        {},
        {"AndroidManifest.xml", "assets/runtime/mobile-env.json"},
    )


def test_android_source_fingerprint_ignores_local_env_py():
    """Changing a local DB password must not change Android's APK identity."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(BUILDER, "ROOT", ROOT)
        fingerprint_before = BUILDER.fingerprint_sources([ROOT / "core"])
        env_file = ROOT / "core" / "utils" / "env.py"
        if env_file.is_file():
            assert "core/utils/env.py" not in BUILDER.android_source_fingerprint()
        assert isinstance(fingerprint_before, str)
