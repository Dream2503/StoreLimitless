"""Regression tests for the Android LOCAL database-migration handoff."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from backend.database.migration_paths import resolve_directory_preview_schema_migration_path

ROOT = Path(__file__).resolve().parents[1]


def _load_android_builder():
    builder_path = ROOT / "android" / "build_android.py"
    spec = importlib.util.spec_from_file_location("storelimitless_android_builder_test", builder_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_android_builder_copies_directory_preview_migration_to_runtime_assets(tmp_path, monkeypatch):
    builder = _load_android_builder()
    source = tmp_path / "source" / "directory_preview.sql"
    destination = tmp_path / "assets" / "runtime" / "migrations" / source.name
    source.parent.mkdir(parents=True)
    source.write_bytes(b"-- canonical migration\\nBEGIN;\\nCOMMIT;\\n")

    monkeypatch.setattr(builder, "DIRECTORY_PREVIEW_MIGRATION_SOURCE", source)
    monkeypatch.setattr(builder, "GENERATED_DIRECTORY_PREVIEW_MIGRATION", destination)

    assert builder.prepare_directory_preview_migration_asset() == destination
    assert destination.read_bytes() == source.read_bytes()


def test_android_runtime_override_resolves_installed_private_migration(tmp_path):
    migration = tmp_path / "private" / "schema-migrations" / "directory_preview.sql"
    migration.parent.mkdir(parents=True)
    migration.write_bytes(b"-- installed APK asset\\n")

    resolved = resolve_directory_preview_schema_migration_path(
        tmp_path / "chaquopy" / "backend" / "database" / "connection.py",
        str(migration),
    )

    assert resolved == migration.resolve()


def test_source_runtime_keeps_repository_migration_resolution():
    expected = ROOT / "supabase" / "migrations" / "20261225030000_directory_preview_schema_cleanup.sql"

    resolved = resolve_directory_preview_schema_migration_path(
        ROOT / "backend" / "database" / "connection.py"
    )

    assert resolved == expected.resolve()


def test_missing_explicit_android_migration_fails_with_install_path():
    missing = Path("/definitely/missing/storelimitless/schema-migration.sql")

    with pytest.raises(RuntimeError, match="directory preview schema migration is missing"):
        resolve_directory_preview_schema_migration_path(
            ROOT / "backend" / "database" / "connection.py",
            str(missing),
        )



def _load_android_mobile_runtime():
    runtime_path = ROOT / "android" / "app" / "src" / "main" / "python" / "mobile_runtime.py"
    spec = importlib.util.spec_from_file_location("storelimitless_android_mobile_runtime_test", runtime_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_android_local_cors_extends_existing_hosted_cors_middleware():
    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware

    runtime = _load_android_mobile_runtime()
    application = FastAPI()
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["https://storelimitless.vercel.app"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    runtime._configure_local_cors(application)

    cors_config = next(
        middleware for middleware in application.user_middleware
        if middleware.cls is CORSMiddleware
    )
    cors_options = runtime._middleware_options(cors_config)
    cors = CORSMiddleware(application, **cors_options)

    assert cors.is_allowed_origin("http://127.0.0.1:5173")
    assert cors.is_allowed_origin("http://localhost:5173")
    assert cors.is_allowed_origin("http://192.168.1.25:5173")
    assert cors.is_allowed_origin("https://storelimitless.vercel.app")
    assert "Content-Range" in cors_options["expose_headers"]


def test_android_local_cors_supports_starlette_027_options_attribute():
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware

    runtime = _load_android_mobile_runtime()
    application = FastAPI()
    application.user_middleware.append(
        SimpleNamespace(
            cls=CORSMiddleware,
            options={
                "allow_origins": ["https://storelimitless.vercel.app"],
                "allow_credentials": True,
                "allow_methods": ["*"],
                "allow_headers": ["*"],
            },
        )
    )

    runtime._configure_local_cors(application)

    cors_config = next(
        middleware for middleware in application.user_middleware
        if middleware.cls is CORSMiddleware
    )
    cors_options = runtime._middleware_options(cors_config)
    cors = CORSMiddleware(application, **cors_options)

    assert cors.is_allowed_origin("http://127.0.0.1:5173")
    assert cors.is_allowed_origin("http://localhost:5173")
    assert cors.is_allowed_origin("http://192.168.1.25:5173")
    assert cors.is_allowed_origin("https://storelimitless.vercel.app")
    assert "Content-Range" in cors_options["expose_headers"]
