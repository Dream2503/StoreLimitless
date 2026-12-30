"""Guard the removal of the retired physical directory counter trigger."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRIGGER_FUNCTION = "storelimitless_maintain_directory_file_count"


def test_directory_migration_drops_triggers_attached_to_legacy_counter_function():
    migration = (
        ROOT / "supabase" / "migrations"
        / "20261225030000_directory_preview_schema_cleanup.sql"
    ).read_text(encoding="utf-8")

    trigger_cleanup = migration.split("DO $drop_legacy_count_triggers$", 1)[1].split(
        "$drop_legacy_count_triggers$;", 1
    )[0]
    function_cleanup = migration.split("DO $drop_legacy_tree_functions$", 1)[1].split(
        "$drop_legacy_tree_functions$;", 1
    )[0]

    assert f"proc.proname = '{TRIGGER_FUNCTION}'" in trigger_cleanup
    assert f"'{TRIGGER_FUNCTION}'" in function_cleanup
    assert "DROP TRIGGER IF EXISTS" in trigger_cleanup
    assert "DROP FUNCTION %s" in function_cleanup


def test_startup_reruns_directory_migration_while_legacy_counter_function_exists():
    connection = (
        ROOT / "backend" / "database" / "connection.py"
    ).read_text(encoding="utf-8")

    readiness = connection.split("def _ensure_preview_metadata_schema", 1)[1].split(
        "\n\ntry:", 1
    )[0]
    assert "AND NOT EXISTS (" in readiness
    assert f"proc.proname = '{TRIGGER_FUNCTION}'" in readiness
    assert "resolve_directory_preview_schema_migration_path(" in readiness
    assert "sql = migration_path.read_text(encoding=\"utf-8\")" in connection


def test_directory_counter_cleanup_does_not_broadly_drop_json_statistics_triggers():
    migration = (
        ROOT / "supabase" / "migrations"
        / "20261225030000_directory_preview_schema_cleanup.sql"
    ).read_text(encoding="utf-8")

    trigger_cleanup = migration.split("DO $drop_legacy_count_triggers$", 1)[1].split(
        "$drop_legacy_count_triggers$;", 1
    )[0]
    assert "proc.prosrc ILIKE '%file_count%'" not in trigger_cleanup


def test_preview_readiness_compares_function_argument_types_without_parameter_names():
    connection = (
        ROOT / "backend" / "database" / "connection.py"
    ).read_text(encoding="utf-8")

    readiness = connection.split("def _ensure_preview_metadata_schema", 1)[1].split(
        "\\n\\ntry:", 1
    )[0]
    assert "pg_catalog.oidvectortypes(proc.proargtypes) = 'text, bigint, text'" in readiness
    assert "pg_catalog.oidvectortypes(proc.proargtypes) = 'text, bigint'" in readiness
    assert (
        "pg_catalog.oidvectypes(proc.proargtypes) NOT IN"
        not in readiness
    )
    assert "pg_catalog.pg_get_function_identity_arguments(proc.oid)" not in readiness


def test_file_links_startup_migration_does_not_transfer_ownership_to_postgres():
    connection = (
        ROOT / "backend" / "database" / "connection.py"
    ).read_text(encoding="utf-8")

    assert "ALTER TABLE public.file_links OWNER TO postgres" not in connection
