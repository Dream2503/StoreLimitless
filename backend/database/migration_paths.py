"""Resolve checked-in SQL migrations for source and embedded runtimes."""

from __future__ import annotations

from pathlib import Path

_DIRECTORY_PREVIEW_MIGRATION = (
    Path("supabase") / "migrations"
    / "20261225030000_directory_preview_schema_cleanup.sql"
)


def resolve_directory_preview_schema_migration_path(
    module_file: str | Path,
    configured_path: str | None = None,
) -> Path:
    """Return the required migration from an explicit runtime path or source tree.

    Android installs this file from its APK into app-private storage and passes
    the absolute path via the runtime environment. Desktop/source runs continue
    to resolve it from the repository root above backend/database.
    """
    configured = str(configured_path or "").strip()
    if configured:
        migration_path = Path(configured).expanduser().resolve()
    else:
        migration_path = Path(module_file).resolve().parents[2] / _DIRECTORY_PREVIEW_MIGRATION

    if not migration_path.is_file():
        raise RuntimeError(
            "The directory preview schema migration is missing. "
            f"Expected it at {migration_path}. "
            "Rebuild the Android APK or restore the supabase/migrations directory for a source run."
        )
    return migration_path
