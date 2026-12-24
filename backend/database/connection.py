"""Database connection setup shared by desktop psycopg and Android pg8000."""

from __future__ import annotations

from datetime import datetime
from typing import TypeAlias

from core.config import IS_ANDROID
from core.utils.env import DATABASE_URL

UserDict: TypeAlias = dict[str, str | int | datetime]
DirectoryDict: TypeAlias = dict[str, int | str | datetime | None]
FileDict: TypeAlias = dict[str, object]

if IS_ANDROID:
    from backend.database.pg8000_adapter import AndroidPostgresPool

    POOL = AndroidPostgresPool(DATABASE_URL)
else:
    from psycopg import Connection
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    POOL: ConnectionPool[Connection[dict[str, int | str | datetime | None]]] = ConnectionPool(
        DATABASE_URL,
        kwargs={"row_factory": dict_row, "connect_timeout": 10},
    )

def _schema_ready(connection) -> bool:
    """Check the split metadata/chunk-reference schema through lightweight catalogs.

    Avoid information_schema.columns and default-expression deparsing here:
    readiness checks run during startup and must not queue behind application
    relation locks.
    """
    row = connection.execute(
        """
        WITH relations AS (
            SELECT c.oid, c.relname, c.relrowsecurity
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
              AND c.relname IN ('users', 'directories', 'files', 'file_links', 'public_links')
        ), attributes AS (
            SELECT r.relname, a.attname, t.typname, a.attnotnull, a.atthasdef
            FROM relations AS r
            JOIN pg_catalog.pg_attribute AS a ON a.attrelid = r.oid
            JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
            JOIN pg_catalog.pg_namespace AS tn ON tn.oid = t.typnamespace
            WHERE a.attnum > 0 AND NOT a.attisdropped AND tn.nspname = 'pg_catalog'
        )
        SELECT
            4 = (SELECT count(*) FROM relations
                 WHERE relname IN ('users', 'directories', 'files', 'file_links'))
            AND NOT EXISTS (SELECT 1 FROM relations WHERE relname = 'public_links')
            AND NOT EXISTS (
                SELECT 1 FROM attributes
                WHERE relname = 'files' AND attname = 'links'
            )
            AND EXISTS (
                SELECT 1 FROM attributes
                WHERE relname = 'file_links' AND attname = 'file_id'
                  AND typname = 'int8' AND attnotnull
            )
            AND EXISTS (
                SELECT 1 FROM attributes
                WHERE relname = 'file_links' AND attname = 'links'
                  AND typname = '_text' AND attnotnull AND atthasdef
            )
            AND EXISTS (
                SELECT 1 FROM attributes
                WHERE relname = 'file_links' AND attname = 'metadata'
                  AND typname = '_text' AND attnotnull AND atthasdef
            )
            AND EXISTS (
                SELECT 1 FROM relations
                WHERE relname = 'file_links' AND relrowsecurity
            )
            AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_constraint AS c
                JOIN relations AS r ON r.oid = c.conrelid
                WHERE r.relname = 'file_links' AND c.contype = 'c'
                  AND c.conname = 'file_links_links_array_check' AND c.convalidated
            )
            AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_constraint AS c
                JOIN relations AS r ON r.oid = c.conrelid
                WHERE r.relname = 'file_links' AND c.contype = 'c'
                  AND pg_catalog.pg_get_constraintdef(c.oid) LIKE '%array_position(metadata,%'
                  AND c.convalidated
            )
            AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_constraint AS c
                JOIN relations AS r ON r.oid = c.conrelid
                WHERE r.relname = 'file_links' AND c.contype = 'p'
                  AND c.conname = 'file_links_pkey'
            )
            AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_constraint AS c
                JOIN relations AS r ON r.oid = c.conrelid
                WHERE r.relname = 'file_links' AND c.contype = 'f'
                  AND c.conname = 'file_links_file_id_fkey'
                  AND c.convalidated AND c.confupdtype = 'c' AND c.confdeltype = 'c'
            )
            AND 2 = (
                SELECT count(*) FROM relations AS r
                JOIN pg_catalog.pg_constraint AS c ON c.conrelid = r.oid
                WHERE c.contype = 'c' AND c.convalidated AND (
                    (r.relname = 'files' AND c.conname = 'ck_files_public_slug_format')
                    OR (r.relname = 'directories' AND c.conname = 'ck_directories_public_slug_format')
                )
            )
            AND 3 = (
                SELECT count(*) FROM relations AS r
                JOIN pg_catalog.pg_index AS i ON i.indrelid = r.oid
                JOIN pg_catalog.pg_class AS ic ON ic.oid = i.indexrelid
                WHERE i.indisvalid AND i.indisready AND (
                    (r.relname = 'files' AND ic.relname = 'uq_files_public_slug' AND i.indisunique)
                    OR (r.relname = 'directories' AND ic.relname = 'uq_directories_public_slug' AND i.indisunique)
                    OR (r.relname = 'files' AND ic.relname = 'idx_files_active_name_lookup')
                )
            ) AS ready;
        """
    ).fetchone()
    return bool(row and row["ready"])


# Additive durable authentication migration, independent of file-schema DDL.
def _session_schema_ready(connection) -> bool:
    row = connection.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
            JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
            WHERE n.nspname = 'public' AND c.relname = 'users'
              AND a.attname = 'session_id' AND NOT a.attisdropped
              AND t.typname = 'uuid'
        ) AND EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = 'device_sessions'
              AND c.relkind = 'r' AND c.relrowsecurity
        ) AND 2 = (
            SELECT count(*) FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_index i ON i.indexrelid = c.oid
            WHERE n.nspname = 'public' AND i.indisvalid AND i.indisready
              AND (c.relname = 'idx_device_sessions_username'
                   OR (c.relname = 'uq_users_session_id' AND i.indisunique))
        ) AS ready;
        """
    ).fetchone()
    return bool(row and row["ready"])


def _ensure_session_schema(connection) -> None:
    if _session_schema_ready(connection):
        return
    connection.execute("SELECT pg_advisory_xact_lock(1968347103);")
    if _session_schema_ready(connection):
        return
    connection.execute(
        """
        ALTER TABLE public.users
            ADD COLUMN IF NOT EXISTS session_id UUID;

        CREATE UNIQUE INDEX IF NOT EXISTS uq_users_session_id
            ON public.users (session_id);

        CREATE TABLE IF NOT EXISTS public.device_sessions (
            token_hash TEXT PRIMARY KEY,
            username TEXT NOT NULL
                REFERENCES public.users(username) ON DELETE CASCADE,
            session_id UUID NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CHECK (length(token_hash) = 64 AND token_hash ~ '^[0-9a-f]+$')
        );

        CREATE INDEX IF NOT EXISTS idx_device_sessions_username
            ON public.device_sessions (username);

        ALTER TABLE public.device_sessions ENABLE ROW LEVEL SECURITY;
        REVOKE ALL ON public.device_sessions FROM PUBLIC;
        """
    )



def _ensure_file_description_schema(connection) -> None:
    """Ensure files.description is a JSONB object, preserving legacy text values."""
    row = connection.execute(
        """
        SELECT t.typname
        FROM pg_catalog.pg_attribute AS a
        JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
        JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
        WHERE n.nspname = 'public' AND c.relname = 'files'
          AND a.attname = 'description' AND a.attnum > 0 AND NOT a.attisdropped;
        """
    ).fetchone()

    if row is None:
        connection.execute("ALTER TABLE public.files ADD COLUMN description JSONB;")
    elif row["typname"] != "jsonb":
        connection.execute(
            r"""
            CREATE OR REPLACE FUNCTION pg_temp.file_description_text_to_jsonb(value TEXT)
            RETURNS JSONB
            LANGUAGE plpgsql
            IMMUTABLE
            AS $description_converter$
            DECLARE
                m TEXT[];
                result JSONB;
            BEGIN
                IF value IS NULL OR btrim(value) = '' THEN
                    RETURN NULL;
                END IF;

                m := regexp_match(value,
                    '^[[:space:]]*([0-9]+)[[:space:]]*[x×][[:space:]]*([0-9]+)[[:space:]]*px[[:space:]]*[·•][[:space:]]*(~)?([0-9]+):([0-5][0-9]):([0-5][0-9])[[:space:]]*$');
                IF m IS NOT NULL THEN
                    result := jsonb_build_object(
                        'width', m[1]::INTEGER,
                        'height', m[2]::INTEGER,
                        'duration_seconds', m[4]::INTEGER * 3600 + m[5]::INTEGER * 60 + m[6]::INTEGER
                    );
                    IF m[3] = '~' THEN
                        result := result || '{"duration_estimated":true}'::jsonb;
                    END IF;
                    RETURN result;
                END IF;

                m := regexp_match(value,
                    '^[[:space:]]*([0-9]+)[[:space:]]*[x×][[:space:]]*([0-9]+)[[:space:]]*px[[:space:]]*$');
                IF m IS NOT NULL THEN
                    RETURN jsonb_build_object('width', m[1]::INTEGER, 'height', m[2]::INTEGER);
                END IF;

                m := regexp_match(value,
                    '^[[:space:]]*(~)?([0-9]+):([0-5][0-9]):([0-5][0-9])[[:space:]]*$');
                IF m IS NOT NULL THEN
                    result := jsonb_build_object(
                        'duration_seconds', m[2]::INTEGER * 3600 + m[3]::INTEGER * 60 + m[4]::INTEGER
                    );
                    IF m[1] = '~' THEN
                        result := result || '{"duration_estimated":true}'::jsonb;
                    END IF;
                    RETURN result;
                END IF;

                m := regexp_match(value,
                    '^[[:space:]]*([0-9,]+)[[:space:]]+lines?[[:space:]]*[·|,][[:space:]]*~?([0-9,]+)[[:space:]]+chars?/line[[:space:]]*$',
                    'i');
                IF m IS NOT NULL THEN
                    RETURN jsonb_build_object(
                        'lines', replace(m[1], ',', '')::INTEGER,
                        'average_chars_per_line', replace(m[2], ',', '')::INTEGER
                    );
                END IF;

                m := regexp_match(value, '^[[:space:]]*([0-9,]+)[[:space:]]+lines?[[:space:]]*$', 'i');
                IF m IS NOT NULL THEN
                    RETURN jsonb_build_object('lines', replace(m[1], ',', '')::INTEGER);
                END IF;

                m := regexp_match(value,
                    '^[[:space:]]*([0-9,]+)[[:space:]]+pages?([[:space:]]+[(]saved[)])?[[:space:]]*,
                    'i');
                IF m IS NOT NULL THEN
                    result := jsonb_build_object('pages', replace(m[1], ',', '')::INTEGER);
                    IF m[2] IS NOT NULL THEN
                        result := result || '{"saved":true}'::jsonb;
                    END IF;
                    RETURN result;
                END IF;

                m := regexp_match(value, '^[[:space:]]*([0-9,]+)[[:space:]]+slides?[[:space:]]*$', 'i');
                IF m IS NOT NULL THEN
                    RETURN jsonb_build_object('slides', replace(m[1], ',', '')::INTEGER);
                END IF;

                RETURN jsonb_build_object('text', value);
            END;
            $description_converter$;

            ALTER TABLE public.files
                ALTER COLUMN description TYPE JSONB
                USING pg_temp.file_description_text_to_jsonb(description::TEXT);
            DROP FUNCTION pg_temp.file_description_text_to_jsonb(TEXT);
            """
        )

    check = connection.execute(
        """
        SELECT 1
        FROM pg_catalog.pg_constraint
        WHERE conrelid = 'public.files'::regclass
          AND conname = 'ck_files_description_object'
          AND contype = 'c' AND convalidated;
        """
    ).fetchone()
    if check is None:
        connection.execute(
            """
            ALTER TABLE public.files
                DROP CONSTRAINT IF EXISTS ck_files_description_object;
            ALTER TABLE public.files
                ADD CONSTRAINT ck_files_description_object
                CHECK (description IS NULL OR jsonb_typeof(description) = 'object') NOT VALID;
            ALTER TABLE public.files
                VALIDATE CONSTRAINT ck_files_description_object;
            """
        )



try:
    with POOL.connection() as connection:
        connection.execute("SET LOCAL lock_timeout = '5s';")
        connection.execute("SET LOCAL statement_timeout = '30s';")
        connection.execute("SET LOCAL idle_in_transaction_session_timeout = '60s';")
        if not _schema_ready(connection):
            connection.execute("SELECT pg_advisory_xact_lock(1968347102);")
            if not _schema_ready(connection):
                connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                username   TEXT PRIMARY KEY,
                password   TEXT        NOT NULL,
                first_name TEXT        NOT NULL,
                last_name  TEXT        NOT NULL,
                created_at TIMESTAMPTZ NOT NULL,
                home_directory_count INTEGER NOT NULL DEFAULT 0,
                home_file_count INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS directories (
                id          BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                path        TEXT        NOT NULL,
                modified_at TIMESTAMPTZ NOT NULL,
                deleted_at  TIMESTAMPTZ,
                directory_count INTEGER NOT NULL DEFAULT 0,
                file_count INTEGER NOT NULL DEFAULT 0,
                public_slug TEXT        NOT NULL DEFAULT replace(gen_random_uuid()::text, '-', ''),
                username    TEXT        NOT NULL,

                CONSTRAINT ck_directories_public_slug_format
                    CHECK (length(public_slug) = 32 AND public_slug ~ '^[0-9a-f]+$'),

                CONSTRAINT fk_directories_user
                    FOREIGN KEY (username)
                        REFERENCES users (username),

                CONSTRAINT unique_directory_path
                    UNIQUE (path, username)
            );

            CREATE TABLE IF NOT EXISTS files (
                id           BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                directory_id BIGINT      NOT NULL,
                username     TEXT        NOT NULL,
                name         TEXT        NOT NULL,
                type         TEXT        NOT NULL,
                size         BIGINT      NOT NULL,
                description  JSONB,
                modified_at  TIMESTAMPTZ NOT NULL,
                deleted_at   TIMESTAMPTZ,
                public_slug  TEXT        NOT NULL DEFAULT replace(gen_random_uuid()::text, '-', ''),

                CONSTRAINT ck_files_public_slug_format
                    CHECK (length(public_slug) = 32 AND public_slug ~ '^[0-9a-f]+$'),

                CONSTRAINT fk_files_directory
                    FOREIGN KEY (directory_id) REFERENCES directories (id),

                CONSTRAINT fk_files_user
                    FOREIGN KEY (username) REFERENCES users (username)
            );

            CREATE TABLE IF NOT EXISTS public.file_links (
                file_id BIGINT PRIMARY KEY,
                links TEXT[] NOT NULL DEFAULT ARRAY[]::text[],
                metadata TEXT[] NOT NULL DEFAULT ARRAY[]::text[],
                CONSTRAINT file_links_file_id_fkey
                    FOREIGN KEY (file_id) REFERENCES public.files(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT file_links_links_array_check
                    CHECK (array_position(links, NULL::text) IS NULL),
                CONSTRAINT file_links_metadata_array_check
                    CHECK (array_position(metadata, NULL::text) IS NULL)
            );

            ALTER TABLE public.file_links
                ADD COLUMN IF NOT EXISTS metadata TEXT[] NOT NULL DEFAULT ARRAY[]::text[];
            UPDATE public.file_links
                SET metadata = COALESCE(metadata, ARRAY[]::text[])
                WHERE metadata IS NULL;
            ALTER TABLE public.file_links
                ALTER COLUMN metadata SET DEFAULT ARRAY[]::text[],
                ALTER COLUMN metadata SET NOT NULL;

            DO $file_links_metadata_check$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_constraint
                    WHERE conrelid = 'public.file_links'::regclass
                      AND contype = 'c'
                      AND pg_catalog.pg_get_constraintdef(oid)
                          LIKE '%array_position(metadata,%'
                ) THEN
                    ALTER TABLE public.file_links
                        ADD CONSTRAINT file_links_metadata_array_check
                        CHECK (array_position(metadata, NULL::text) IS NULL) NOT VALID;
                    ALTER TABLE public.file_links
                        VALIDATE CONSTRAINT file_links_metadata_array_check;
                END IF;
            END;
            $file_links_metadata_check$;

            -- Upgrade existing JSONB [message_reference, CDN URL] pairs to
            -- ordered text[] message references. Only element zero survives.
            DO $file_links_text_array_migration$
            DECLARE
                current_links_type TEXT;
            BEGIN
                SELECT t.typname
                INTO current_links_type
                FROM pg_catalog.pg_attribute AS a
                JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
                WHERE a.attrelid = 'public.file_links'::regclass
                  AND a.attname = 'links'
                  AND a.attnum > 0
                  AND NOT a.attisdropped;

                IF current_links_type = 'jsonb' THEN
                    ALTER TABLE public.file_links
                        ADD COLUMN links_text TEXT[] NOT NULL DEFAULT ARRAY[]::text[];

                    UPDATE public.file_links AS fl
                    SET links_text = COALESCE(
                        (
                            SELECT array_agg(item.value ->> 0 ORDER BY item.ordinal)
                            FROM jsonb_array_elements(fl.links) WITH ORDINALITY
                                AS item(value, ordinal)
                        ),
                        ARRAY[]::text[]
                    );

                    ALTER TABLE public.file_links
                        DROP CONSTRAINT IF EXISTS file_links_links_array_check;
                    ALTER TABLE public.file_links DROP COLUMN links;
                    ALTER TABLE public.file_links RENAME COLUMN links_text TO links;
                ELSIF current_links_type = '_varchar' THEN
                    ALTER TABLE public.file_links
                        DROP CONSTRAINT IF EXISTS file_links_links_array_check;
                    ALTER TABLE public.file_links
                        ALTER COLUMN links DROP DEFAULT;
                    ALTER TABLE public.file_links
                        ALTER COLUMN links TYPE TEXT[] USING links::text[];
                ELSIF current_links_type <> '_text' THEN
                    RAISE EXCEPTION 'Unsupported public.file_links.links type: %', current_links_type;
                END IF;

                ALTER TABLE public.file_links
                    ALTER COLUMN links SET DEFAULT ARRAY[]::text[];
                ALTER TABLE public.file_links
                    DROP CONSTRAINT IF EXISTS file_links_links_array_check;
                ALTER TABLE public.file_links
                    ADD CONSTRAINT file_links_links_array_check
                    CHECK (array_position(links, NULL::text) IS NULL);
            END;
            $file_links_text_array_migration$;

            -- Move legacy inline chunk references into the one-to-one file_links table.
            -- JSONB pairs contribute only their durable message reference; text[] values
            -- are copied directly in their existing order.
            DO $file_links_split_migration$
            DECLARE
                links_type TEXT;
            BEGIN
                SELECT t.typname
                INTO links_type
                FROM pg_catalog.pg_attribute AS a
                JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
                WHERE a.attrelid = 'public.files'::regclass
                  AND a.attname = 'links'
                  AND a.attnum > 0
                  AND NOT a.attisdropped;

                -- The column may already have been removed by the live database
                -- migration. Treat that as the completed state, not as an unsupported
                -- type; then the idempotent insert below backfills any missing rows.
                IF links_type IS NULL THEN
                    NULL;
                ELSIF links_type = 'jsonb' THEN
                    INSERT INTO public.file_links (file_id, links, metadata)
                    SELECT f.id,
                           COALESCE(
                               (
                                   SELECT array_agg(item.value ->> 0 ORDER BY item.ordinal)
                                   FROM jsonb_array_elements(COALESCE(f.links, '[]'::jsonb))
                                       WITH ORDINALITY AS item(value, ordinal)
                               ),
                               ARRAY[]::text[]
                           ),
                           ARRAY[]::text[]
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IN ('_text', '_varchar') THEN
                    INSERT INTO public.file_links (file_id, links, metadata)
                    SELECT f.id, COALESCE(f.links::text[], ARRAY[]::text[]), ARRAY[]::text[]
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IS NOT NULL THEN
                    RAISE EXCEPTION 'Unsupported files.links type: %', links_type;
                END IF;

                INSERT INTO public.file_links (file_id, links, metadata)
                SELECT id, ARRAY[]::text[], ARRAY[]::text[]
                FROM public.files
                ON CONFLICT (file_id) DO NOTHING;

                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_constraint
                    WHERE conrelid = 'public.file_links'::regclass
                      AND conname = 'file_links_file_id_fkey'
                      AND contype = 'f'
                      AND convalidated
                      AND confupdtype = 'c'
                      AND confdeltype = 'c'
                ) THEN
                    ALTER TABLE public.file_links
                        DROP CONSTRAINT IF EXISTS file_links_file_id_fkey;
                    ALTER TABLE public.file_links
                        ADD CONSTRAINT file_links_file_id_fkey
                        FOREIGN KEY (file_id) REFERENCES public.files(id)
                        ON UPDATE CASCADE ON DELETE CASCADE;
                END IF;
            END;
            $file_links_split_migration$;

            ALTER TABLE public.file_links OWNER TO postgres;
            ALTER TABLE public.file_links ENABLE ROW LEVEL SECURITY;
            REVOKE ALL ON TABLE public.file_links FROM PUBLIC, anon, authenticated;
            GRANT ALL PRIVILEGES ON TABLE public.file_links TO service_role;

            -- Give every directory a stable opaque public ID, including existing folders.
            ALTER TABLE directories ADD COLUMN IF NOT EXISTS public_slug TEXT;
            ALTER TABLE directories
                ALTER COLUMN public_slug SET DEFAULT replace(gen_random_uuid()::text, '-', '');

            UPDATE directories
            SET public_slug = replace(gen_random_uuid()::text, '-', '')
            WHERE public_slug IS NULL
               OR length(public_slug) <> 32
               OR public_slug !~ '^[0-9a-f]+$';

            ALTER TABLE directories ALTER COLUMN public_slug SET NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS uq_directories_public_slug
                ON directories (public_slug);

            ALTER TABLE directories DROP CONSTRAINT IF EXISTS ck_directories_public_slug_format;
            ALTER TABLE directories ADD CONSTRAINT ck_directories_public_slug_format
                CHECK (length(public_slug) = 32 AND public_slug ~ '^[0-9a-f]+$');

            -- Upgrade databases that already have the files table.
            ALTER TABLE files ADD COLUMN IF NOT EXISTS public_slug TEXT;
            ALTER TABLE files
                ALTER COLUMN public_slug SET DEFAULT replace(gen_random_uuid()::text, '-', '');

            -- If an older deployment still has public_links, copy its current IDs first.
            DO $public_link_migration$
            BEGIN
                IF to_regclass('public.public_links') IS NOT NULL THEN
                    EXECUTE '
                        UPDATE public.files AS f
                        SET public_slug = pl.slug
                        FROM public.public_links AS pl
                        WHERE pl.file_id = f.id
                          AND pl.username = f.username
                    ';
                END IF;
            END;
            $public_link_migration$;

            -- Give every file one canonical 32-character lowercase hexadecimal slug.
            UPDATE files
            SET public_slug = replace(gen_random_uuid()::text, '-', '')
            WHERE public_slug IS NULL
               OR length(public_slug) <> 32
               OR public_slug !~ '^[0-9a-f]+$';

            ALTER TABLE files ALTER COLUMN public_slug SET NOT NULL;

            CREATE UNIQUE INDEX IF NOT EXISTS uq_files_public_slug
                ON files (public_slug);

            -- Match active filenames without loading and deserializing the user's full in-memory file metadata cache.
            CREATE INDEX IF NOT EXISTS idx_files_active_name_lookup
                ON files (username, directory_id, name)
                WHERE deleted_at IS NULL;

            ALTER TABLE files DROP CONSTRAINT IF EXISTS ck_files_public_slug_format;
            ALTER TABLE files ADD CONSTRAINT ck_files_public_slug_format
                CHECK (length(public_slug) = 32 AND public_slug ~ '^[0-9a-f]+$');

            DROP TABLE IF EXISTS public_links;


            """
                )
        _ensure_file_description_schema(connection)
        _ensure_session_schema(connection)
        # Positive device_sessions records supersede the old revocation-marker table.
        connection.execute("DROP TABLE IF EXISTS public.auth_sessions;")
        session_agent_ready = """
            SELECT EXISTS (
                SELECT 1 FROM pg_catalog.pg_attribute a
                JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = 'device_sessions'
                AND a.attname = 'user_agent' AND a.attnum > 0 AND NOT a.attisdropped
            ) AS ready
        """
        if not connection.execute(session_agent_ready).fetchone()["ready"]:
            connection.execute("SELECT pg_advisory_xact_lock(1968347105)")
            if not connection.execute(session_agent_ready).fetchone()["ready"]:
                connection.execute("ALTER TABLE public.device_sessions ADD COLUMN user_agent TEXT NOT NULL DEFAULT ''")
        # Store labels, including the reserved "favorite" label, in one nullable
        # JSONB array. SQL NULL means that a file/folder has no tags.
        connection.execute("SELECT pg_advisory_xact_lock(1968347108)")
        connection.execute("SET LOCAL statement_timeout = '120s'")
        connection.execute("""
            ALTER TABLE public.files
                ADD COLUMN IF NOT EXISTS tags JSONB,
                ADD COLUMN IF NOT EXISTS resume_state JSONB NOT NULL DEFAULT '{}'::jsonb;
            ALTER TABLE public.directories
                ADD COLUMN IF NOT EXISTS tags JSONB;

            ALTER TABLE public.files ALTER COLUMN tags DROP NOT NULL;
            ALTER TABLE public.files ALTER COLUMN tags DROP DEFAULT;
            ALTER TABLE public.directories ALTER COLUMN tags DROP NOT NULL;
            ALTER TABLE public.directories ALTER COLUMN tags DROP DEFAULT;

            ALTER TABLE public.files DROP CONSTRAINT IF EXISTS ck_files_tags_object;
            ALTER TABLE public.files DROP CONSTRAINT IF EXISTS ck_files_tags_array;
            ALTER TABLE public.directories DROP CONSTRAINT IF EXISTS ck_directories_tags_object;
            ALTER TABLE public.directories DROP CONSTRAINT IF EXISTS ck_directories_tags_array;

            -- Preserve an older scalar favorite column before removing it.
            DO $legacy_favorite_columns$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM pg_catalog.pg_attribute
                    WHERE attrelid = 'public.files'::regclass
                      AND attname = 'favorite' AND attnum > 0 AND NOT attisdropped
                ) THEN
                    EXECUTE $sql$
                        UPDATE public.files
                        SET tags = CASE WHEN favorite IS TRUE THEN
                            (CASE
                                WHEN jsonb_typeof(tags) = 'array' THEN tags
                                WHEN jsonb_typeof(tags) = 'object'
                                    THEN COALESCE(tags->'tags', tags->'items', '[]'::jsonb)
                                ELSE '[]'::jsonb
                            END) || '["favorite"]'::jsonb
                            ELSE tags END
                    $sql$;
                    ALTER TABLE public.files DROP COLUMN favorite;
                END IF;
                IF EXISTS (
                    SELECT 1 FROM pg_catalog.pg_attribute
                    WHERE attrelid = 'public.directories'::regclass
                      AND attname = 'favorite' AND attnum > 0 AND NOT attisdropped
                ) THEN
                    EXECUTE $sql$
                        UPDATE public.directories
                        SET tags = CASE WHEN favorite IS TRUE THEN
                            (CASE
                                WHEN jsonb_typeof(tags) = 'array' THEN tags
                                WHEN jsonb_typeof(tags) = 'object'
                                    THEN COALESCE(tags->'tags', tags->'items', '[]'::jsonb)
                                ELSE '[]'::jsonb
                            END) || '["favorite"]'::jsonb
                            ELSE tags END
                    $sql$;
                    ALTER TABLE public.directories DROP COLUMN favorite;
                END IF;
            END;
            $legacy_favorite_columns$;

            ALTER TABLE public.files DROP COLUMN IF EXISTS last_opened;
            ALTER TABLE public.files DROP COLUMN IF EXISTS position_seconds;
            ALTER TABLE public.files DROP COLUMN IF EXISTS duration_seconds;
            ALTER TABLE public.files DROP COLUMN IF EXISTS playback_updated;

            -- Convert transitional objects and arrays to one deduplicated
            -- string array. jsonb_agg returns SQL NULL for an empty tag set.
            UPDATE public.files AS f
            SET tags = (
                SELECT jsonb_agg(to_jsonb(normalized.tag) ORDER BY normalized.ordinal)
                FROM (
                    SELECT DISTINCT ON (lower(btrim(source.tag)))
                        btrim(source.tag) AS tag, source.ordinal
                    FROM (
                        SELECT value AS tag, ordinal
                        FROM jsonb_array_elements_text(
                            CASE
                                WHEN jsonb_typeof(f.tags) = 'array' THEN f.tags
                                WHEN jsonb_typeof(f.tags) = 'object'
                                    THEN COALESCE(f.tags->'tags', f.tags->'items', '[]'::jsonb)
                                ELSE '[]'::jsonb
                            END
                        ) WITH ORDINALITY AS old_tags(value, ordinal)
                        UNION ALL
                        SELECT 'favorite', 2147483647::bigint
                        WHERE jsonb_typeof(f.tags) = 'object'
                          AND COALESCE((f.tags->>'favorite')::boolean, FALSE)
                    ) AS source
                    WHERE btrim(source.tag) <> ''
                    ORDER BY lower(btrim(source.tag)), source.ordinal
                ) AS normalized
            )
            WHERE f.tags IS NOT NULL;

            UPDATE public.directories AS d
            SET tags = (
                SELECT jsonb_agg(to_jsonb(normalized.tag) ORDER BY normalized.ordinal)
                FROM (
                    SELECT DISTINCT ON (lower(btrim(source.tag)))
                        btrim(source.tag) AS tag, source.ordinal
                    FROM (
                        SELECT value AS tag, ordinal
                        FROM jsonb_array_elements_text(
                            CASE
                                WHEN jsonb_typeof(d.tags) = 'array' THEN d.tags
                                WHEN jsonb_typeof(d.tags) = 'object'
                                    THEN COALESCE(d.tags->'tags', d.tags->'items', '[]'::jsonb)
                                ELSE '[]'::jsonb
                            END
                        ) WITH ORDINALITY AS old_tags(value, ordinal)
                        UNION ALL
                        SELECT 'favorite', 2147483647::bigint
                        WHERE jsonb_typeof(d.tags) = 'object'
                          AND COALESCE((d.tags->>'favorite')::boolean, FALSE)
                    ) AS source
                    WHERE btrim(source.tag) <> ''
                    ORDER BY lower(btrim(source.tag)), source.ordinal
                ) AS normalized
            )
            WHERE d.tags IS NOT NULL;

            DO $tag_array_constraints$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_constraint
                    WHERE conrelid = 'public.files'::regclass
                      AND conname = 'ck_files_tags_nullable_array'
                ) THEN
                    ALTER TABLE public.files ADD CONSTRAINT ck_files_tags_nullable_array
                        CHECK (tags IS NULL OR jsonb_typeof(tags) = 'array') NOT VALID;
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_constraint
                    WHERE conrelid = 'public.directories'::regclass
                      AND conname = 'ck_directories_tags_nullable_array'
                ) THEN
                    ALTER TABLE public.directories ADD CONSTRAINT ck_directories_tags_nullable_array
                        CHECK (tags IS NULL OR jsonb_typeof(tags) = 'array') NOT VALID;
                END IF;
            END;
            $tag_array_constraints$;

            ALTER TABLE public.files VALIDATE CONSTRAINT ck_files_tags_nullable_array;
            ALTER TABLE public.directories VALIDATE CONSTRAINT ck_directories_tags_nullable_array;

            DROP INDEX IF EXISTS public.idx_files_favorite;
            DROP INDEX IF EXISTS public.idx_directories_favorite;
            CREATE INDEX IF NOT EXISTS idx_files_favorite_tags
                ON public.files (username, modified_at DESC)
                WHERE tags @> '["favorite"]'::jsonb;
            CREATE INDEX IF NOT EXISTS idx_directories_favorite_tags
                ON public.directories (username, modified_at DESC)
                WHERE tags @> '["favorite"]'::jsonb;

            CREATE INDEX IF NOT EXISTS idx_files_directory_id
                ON public.files (directory_id);
            DROP INDEX IF EXISTS public.idx_files_tags;
            DROP INDEX IF EXISTS public.idx_directories_tags;
            DROP INDEX IF EXISTS public.idx_files_last_opened;
        """)
        connection.commit()



except Exception as e:
    from core.storage import Database
    from core.utils import sanitize_sensitive_urls, write_log

    write_log(
        "ERROR",
        Database,
        "DATABASE INIT",
        "server",
        f"PostgreSQL connection or schema initialization failed: {type(e).__name__}: "
        f"{sanitize_sensitive_urls(str(e))[:300]}",
    )
    raise
,
                    'i');
                IF m IS NOT NULL THEN
                    result := jsonb_build_object('pages', replace(m[1], ',', '')::INTEGER);
                    IF m[2] IS NOT NULL THEN
                        result := result || '{"saved":true}'::jsonb;
                    END IF;
                    RETURN result;
                END IF;

                m := regexp_match(value, '^[[:space:]]*([0-9,]+)[[:space:]]+slides?[[:space:]]*$', 'i');
                IF m IS NOT NULL THEN
                    RETURN jsonb_build_object('slides', replace(m[1], ',', '')::INTEGER);
                END IF;

                RETURN jsonb_build_object('text', value);
            END;
            $description_converter$;

            ALTER TABLE public.files
                ALTER COLUMN description TYPE JSONB
                USING pg_temp.file_description_text_to_jsonb(description::TEXT);
            DROP FUNCTION pg_temp.file_description_text_to_jsonb(TEXT);
            """
        )

    check = connection.execute(
        """
        SELECT 1
        FROM pg_catalog.pg_constraint
        WHERE conrelid = 'public.files'::regclass
          AND conname = 'ck_files_description_object'
          AND contype = 'c' AND convalidated;
        """
    ).fetchone()
    if check is None:
        connection.execute(
            """
            ALTER TABLE public.files
                DROP CONSTRAINT IF EXISTS ck_files_description_object;
            ALTER TABLE public.files
                ADD CONSTRAINT ck_files_description_object
                CHECK (description IS NULL OR jsonb_typeof(description) = 'object') NOT VALID;
            ALTER TABLE public.files
                VALIDATE CONSTRAINT ck_files_description_object;
            """
        )



try:
    with POOL.connection() as connection:
        connection.execute("SET LOCAL lock_timeout = '5s';")
        connection.execute("SET LOCAL statement_timeout = '30s';")
        connection.execute("SET LOCAL idle_in_transaction_session_timeout = '60s';")
        if not _schema_ready(connection):
            connection.execute("SELECT pg_advisory_xact_lock(1968347102);")
            if not _schema_ready(connection):
                connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                username   TEXT PRIMARY KEY,
                password   TEXT        NOT NULL,
                first_name TEXT        NOT NULL,
                last_name  TEXT        NOT NULL,
                created_at TIMESTAMPTZ NOT NULL,
                home_directory_count INTEGER NOT NULL DEFAULT 0,
                home_file_count INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS directories (
                id          BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                path        TEXT        NOT NULL,
                modified_at TIMESTAMPTZ NOT NULL,
                deleted_at  TIMESTAMPTZ,
                directory_count INTEGER NOT NULL DEFAULT 0,
                file_count INTEGER NOT NULL DEFAULT 0,
                public_slug TEXT        NOT NULL DEFAULT replace(gen_random_uuid()::text, '-', ''),
                username    TEXT        NOT NULL,

                CONSTRAINT ck_directories_public_slug_format
                    CHECK (length(public_slug) = 32 AND public_slug ~ '^[0-9a-f]+$'),

                CONSTRAINT fk_directories_user
                    FOREIGN KEY (username)
                        REFERENCES users (username),

                CONSTRAINT unique_directory_path
                    UNIQUE (path, username)
            );

            CREATE TABLE IF NOT EXISTS files (
                id           BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                directory_id BIGINT      NOT NULL,
                username     TEXT        NOT NULL,
                name         TEXT        NOT NULL,
                type         TEXT        NOT NULL,
                size         BIGINT      NOT NULL,
                description  JSONB,
                modified_at  TIMESTAMPTZ NOT NULL,
                deleted_at   TIMESTAMPTZ,
                public_slug  TEXT        NOT NULL DEFAULT replace(gen_random_uuid()::text, '-', ''),

                CONSTRAINT ck_files_public_slug_format
                    CHECK (length(public_slug) = 32 AND public_slug ~ '^[0-9a-f]+$'),

                CONSTRAINT fk_files_directory
                    FOREIGN KEY (directory_id) REFERENCES directories (id),

                CONSTRAINT fk_files_user
                    FOREIGN KEY (username) REFERENCES users (username)
            );

            CREATE TABLE IF NOT EXISTS public.file_links (
                file_id BIGINT PRIMARY KEY,
                links TEXT[] NOT NULL DEFAULT ARRAY[]::text[],
                metadata TEXT[] NOT NULL DEFAULT ARRAY[]::text[],
                CONSTRAINT file_links_file_id_fkey
                    FOREIGN KEY (file_id) REFERENCES public.files(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT file_links_links_array_check
                    CHECK (array_position(links, NULL::text) IS NULL),
                CONSTRAINT file_links_metadata_array_check
                    CHECK (array_position(metadata, NULL::text) IS NULL)
            );

            ALTER TABLE public.file_links
                ADD COLUMN IF NOT EXISTS metadata TEXT[] NOT NULL DEFAULT ARRAY[]::text[];
            UPDATE public.file_links
                SET metadata = COALESCE(metadata, ARRAY[]::text[])
                WHERE metadata IS NULL;
            ALTER TABLE public.file_links
                ALTER COLUMN metadata SET DEFAULT ARRAY[]::text[],
                ALTER COLUMN metadata SET NOT NULL;

            DO $file_links_metadata_check$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_constraint
                    WHERE conrelid = 'public.file_links'::regclass
                      AND contype = 'c'
                      AND pg_catalog.pg_get_constraintdef(oid)
                          LIKE '%array_position(metadata,%'
                ) THEN
                    ALTER TABLE public.file_links
                        ADD CONSTRAINT file_links_metadata_array_check
                        CHECK (array_position(metadata, NULL::text) IS NULL) NOT VALID;
                    ALTER TABLE public.file_links
                        VALIDATE CONSTRAINT file_links_metadata_array_check;
                END IF;
            END;
            $file_links_metadata_check$;

            -- Upgrade existing JSONB [message_reference, CDN URL] pairs to
            -- ordered text[] message references. Only element zero survives.
            DO $file_links_text_array_migration$
            DECLARE
                current_links_type TEXT;
            BEGIN
                SELECT t.typname
                INTO current_links_type
                FROM pg_catalog.pg_attribute AS a
                JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
                WHERE a.attrelid = 'public.file_links'::regclass
                  AND a.attname = 'links'
                  AND a.attnum > 0
                  AND NOT a.attisdropped;

                IF current_links_type = 'jsonb' THEN
                    ALTER TABLE public.file_links
                        ADD COLUMN links_text TEXT[] NOT NULL DEFAULT ARRAY[]::text[];

                    UPDATE public.file_links AS fl
                    SET links_text = COALESCE(
                        (
                            SELECT array_agg(item.value ->> 0 ORDER BY item.ordinal)
                            FROM jsonb_array_elements(fl.links) WITH ORDINALITY
                                AS item(value, ordinal)
                        ),
                        ARRAY[]::text[]
                    );

                    ALTER TABLE public.file_links
                        DROP CONSTRAINT IF EXISTS file_links_links_array_check;
                    ALTER TABLE public.file_links DROP COLUMN links;
                    ALTER TABLE public.file_links RENAME COLUMN links_text TO links;
                ELSIF current_links_type = '_varchar' THEN
                    ALTER TABLE public.file_links
                        DROP CONSTRAINT IF EXISTS file_links_links_array_check;
                    ALTER TABLE public.file_links
                        ALTER COLUMN links DROP DEFAULT;
                    ALTER TABLE public.file_links
                        ALTER COLUMN links TYPE TEXT[] USING links::text[];
                ELSIF current_links_type <> '_text' THEN
                    RAISE EXCEPTION 'Unsupported public.file_links.links type: %', current_links_type;
                END IF;

                ALTER TABLE public.file_links
                    ALTER COLUMN links SET DEFAULT ARRAY[]::text[];
                ALTER TABLE public.file_links
                    DROP CONSTRAINT IF EXISTS file_links_links_array_check;
                ALTER TABLE public.file_links
                    ADD CONSTRAINT file_links_links_array_check
                    CHECK (array_position(links, NULL::text) IS NULL);
            END;
            $file_links_text_array_migration$;

            -- Move legacy inline chunk references into the one-to-one file_links table.
            -- JSONB pairs contribute only their durable message reference; text[] values
            -- are copied directly in their existing order.
            DO $file_links_split_migration$
            DECLARE
                links_type TEXT;
            BEGIN
                SELECT t.typname
                INTO links_type
                FROM pg_catalog.pg_attribute AS a
                JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
                WHERE a.attrelid = 'public.files'::regclass
                  AND a.attname = 'links'
                  AND a.attnum > 0
                  AND NOT a.attisdropped;

                -- The column may already have been removed by the live database
                -- migration. Treat that as the completed state, not as an unsupported
                -- type; then the idempotent insert below backfills any missing rows.
                IF links_type IS NULL THEN
                    NULL;
                ELSIF links_type = 'jsonb' THEN
                    INSERT INTO public.file_links (file_id, links, metadata)
                    SELECT f.id,
                           COALESCE(
                               (
                                   SELECT array_agg(item.value ->> 0 ORDER BY item.ordinal)
                                   FROM jsonb_array_elements(COALESCE(f.links, '[]'::jsonb))
                                       WITH ORDINALITY AS item(value, ordinal)
                               ),
                               ARRAY[]::text[]
                           ),
                           ARRAY[]::text[]
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IN ('_text', '_varchar') THEN
                    INSERT INTO public.file_links (file_id, links, metadata)
                    SELECT f.id, COALESCE(f.links::text[], ARRAY[]::text[]), ARRAY[]::text[]
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IS NOT NULL THEN
                    RAISE EXCEPTION 'Unsupported files.links type: %', links_type;
                END IF;

                INSERT INTO public.file_links (file_id, links, metadata)
                SELECT id, ARRAY[]::text[], ARRAY[]::text[]
                FROM public.files
                ON CONFLICT (file_id) DO NOTHING;

                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_constraint
                    WHERE conrelid = 'public.file_links'::regclass
                      AND conname = 'file_links_file_id_fkey'
                      AND contype = 'f'
                      AND convalidated
                      AND confupdtype = 'c'
                      AND confdeltype = 'c'
                ) THEN
                    ALTER TABLE public.file_links
                        DROP CONSTRAINT IF EXISTS file_links_file_id_fkey;
                    ALTER TABLE public.file_links
                        ADD CONSTRAINT file_links_file_id_fkey
                        FOREIGN KEY (file_id) REFERENCES public.files(id)
                        ON UPDATE CASCADE ON DELETE CASCADE;
                END IF;
            END;
            $file_links_split_migration$;

            ALTER TABLE public.file_links OWNER TO postgres;
            ALTER TABLE public.file_links ENABLE ROW LEVEL SECURITY;
            REVOKE ALL ON TABLE public.file_links FROM PUBLIC, anon, authenticated;
            GRANT ALL PRIVILEGES ON TABLE public.file_links TO service_role;

            -- Give every directory a stable opaque public ID, including existing folders.
            ALTER TABLE directories ADD COLUMN IF NOT EXISTS public_slug TEXT;
            ALTER TABLE directories
                ALTER COLUMN public_slug SET DEFAULT replace(gen_random_uuid()::text, '-', '');

            UPDATE directories
            SET public_slug = replace(gen_random_uuid()::text, '-', '')
            WHERE public_slug IS NULL
               OR length(public_slug) <> 32
               OR public_slug !~ '^[0-9a-f]+$';

            ALTER TABLE directories ALTER COLUMN public_slug SET NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS uq_directories_public_slug
                ON directories (public_slug);

            ALTER TABLE directories DROP CONSTRAINT IF EXISTS ck_directories_public_slug_format;
            ALTER TABLE directories ADD CONSTRAINT ck_directories_public_slug_format
                CHECK (length(public_slug) = 32 AND public_slug ~ '^[0-9a-f]+$');

            -- Upgrade databases that already have the files table.
            ALTER TABLE files ADD COLUMN IF NOT EXISTS public_slug TEXT;
            ALTER TABLE files
                ALTER COLUMN public_slug SET DEFAULT replace(gen_random_uuid()::text, '-', '');

            -- If an older deployment still has public_links, copy its current IDs first.
            DO $public_link_migration$
            BEGIN
                IF to_regclass('public.public_links') IS NOT NULL THEN
                    EXECUTE '
                        UPDATE public.files AS f
                        SET public_slug = pl.slug
                        FROM public.public_links AS pl
                        WHERE pl.file_id = f.id
                          AND pl.username = f.username
                    ';
                END IF;
            END;
            $public_link_migration$;

            -- Give every file one canonical 32-character lowercase hexadecimal slug.
            UPDATE files
            SET public_slug = replace(gen_random_uuid()::text, '-', '')
            WHERE public_slug IS NULL
               OR length(public_slug) <> 32
               OR public_slug !~ '^[0-9a-f]+$';

            ALTER TABLE files ALTER COLUMN public_slug SET NOT NULL;

            CREATE UNIQUE INDEX IF NOT EXISTS uq_files_public_slug
                ON files (public_slug);

            -- Match active filenames without loading and deserializing the user's full in-memory file metadata cache.
            CREATE INDEX IF NOT EXISTS idx_files_active_name_lookup
                ON files (username, directory_id, name)
                WHERE deleted_at IS NULL;

            ALTER TABLE files DROP CONSTRAINT IF EXISTS ck_files_public_slug_format;
            ALTER TABLE files ADD CONSTRAINT ck_files_public_slug_format
                CHECK (length(public_slug) = 32 AND public_slug ~ '^[0-9a-f]+$');

            DROP TABLE IF EXISTS public_links;


            """
                )
        _ensure_file_description_schema(connection)
        _ensure_session_schema(connection)
        # Positive device_sessions records supersede the old revocation-marker table.
        connection.execute("DROP TABLE IF EXISTS public.auth_sessions;")
        session_agent_ready = """
            SELECT EXISTS (
                SELECT 1 FROM pg_catalog.pg_attribute a
                JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = 'device_sessions'
                AND a.attname = 'user_agent' AND a.attnum > 0 AND NOT a.attisdropped
            ) AS ready
        """
        if not connection.execute(session_agent_ready).fetchone()["ready"]:
            connection.execute("SELECT pg_advisory_xact_lock(1968347105)")
            if not connection.execute(session_agent_ready).fetchone()["ready"]:
                connection.execute("ALTER TABLE public.device_sessions ADD COLUMN user_agent TEXT NOT NULL DEFAULT ''")
        # Store labels, including the reserved "favorite" label, in one nullable
        # JSONB array. SQL NULL means that a file/folder has no tags.
        connection.execute("SELECT pg_advisory_xact_lock(1968347108)")
        connection.execute("SET LOCAL statement_timeout = '120s'")
        connection.execute("""
            ALTER TABLE public.files
                ADD COLUMN IF NOT EXISTS tags JSONB,
                ADD COLUMN IF NOT EXISTS resume_state JSONB NOT NULL DEFAULT '{}'::jsonb;
            ALTER TABLE public.directories
                ADD COLUMN IF NOT EXISTS tags JSONB;

            ALTER TABLE public.files ALTER COLUMN tags DROP NOT NULL;
            ALTER TABLE public.files ALTER COLUMN tags DROP DEFAULT;
            ALTER TABLE public.directories ALTER COLUMN tags DROP NOT NULL;
            ALTER TABLE public.directories ALTER COLUMN tags DROP DEFAULT;

            ALTER TABLE public.files DROP CONSTRAINT IF EXISTS ck_files_tags_object;
            ALTER TABLE public.files DROP CONSTRAINT IF EXISTS ck_files_tags_array;
            ALTER TABLE public.directories DROP CONSTRAINT IF EXISTS ck_directories_tags_object;
            ALTER TABLE public.directories DROP CONSTRAINT IF EXISTS ck_directories_tags_array;

            -- Preserve an older scalar favorite column before removing it.
            DO $legacy_favorite_columns$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM pg_catalog.pg_attribute
                    WHERE attrelid = 'public.files'::regclass
                      AND attname = 'favorite' AND attnum > 0 AND NOT attisdropped
                ) THEN
                    EXECUTE $sql$
                        UPDATE public.files
                        SET tags = CASE WHEN favorite IS TRUE THEN
                            (CASE
                                WHEN jsonb_typeof(tags) = 'array' THEN tags
                                WHEN jsonb_typeof(tags) = 'object'
                                    THEN COALESCE(tags->'tags', tags->'items', '[]'::jsonb)
                                ELSE '[]'::jsonb
                            END) || '["favorite"]'::jsonb
                            ELSE tags END
                    $sql$;
                    ALTER TABLE public.files DROP COLUMN favorite;
                END IF;
                IF EXISTS (
                    SELECT 1 FROM pg_catalog.pg_attribute
                    WHERE attrelid = 'public.directories'::regclass
                      AND attname = 'favorite' AND attnum > 0 AND NOT attisdropped
                ) THEN
                    EXECUTE $sql$
                        UPDATE public.directories
                        SET tags = CASE WHEN favorite IS TRUE THEN
                            (CASE
                                WHEN jsonb_typeof(tags) = 'array' THEN tags
                                WHEN jsonb_typeof(tags) = 'object'
                                    THEN COALESCE(tags->'tags', tags->'items', '[]'::jsonb)
                                ELSE '[]'::jsonb
                            END) || '["favorite"]'::jsonb
                            ELSE tags END
                    $sql$;
                    ALTER TABLE public.directories DROP COLUMN favorite;
                END IF;
            END;
            $legacy_favorite_columns$;

            ALTER TABLE public.files DROP COLUMN IF EXISTS last_opened;
            ALTER TABLE public.files DROP COLUMN IF EXISTS position_seconds;
            ALTER TABLE public.files DROP COLUMN IF EXISTS duration_seconds;
            ALTER TABLE public.files DROP COLUMN IF EXISTS playback_updated;

            -- Convert transitional objects and arrays to one deduplicated
            -- string array. jsonb_agg returns SQL NULL for an empty tag set.
            UPDATE public.files AS f
            SET tags = (
                SELECT jsonb_agg(to_jsonb(normalized.tag) ORDER BY normalized.ordinal)
                FROM (
                    SELECT DISTINCT ON (lower(btrim(source.tag)))
                        btrim(source.tag) AS tag, source.ordinal
                    FROM (
                        SELECT value AS tag, ordinal
                        FROM jsonb_array_elements_text(
                            CASE
                                WHEN jsonb_typeof(f.tags) = 'array' THEN f.tags
                                WHEN jsonb_typeof(f.tags) = 'object'
                                    THEN COALESCE(f.tags->'tags', f.tags->'items', '[]'::jsonb)
                                ELSE '[]'::jsonb
                            END
                        ) WITH ORDINALITY AS old_tags(value, ordinal)
                        UNION ALL
                        SELECT 'favorite', 2147483647::bigint
                        WHERE jsonb_typeof(f.tags) = 'object'
                          AND COALESCE((f.tags->>'favorite')::boolean, FALSE)
                    ) AS source
                    WHERE btrim(source.tag) <> ''
                    ORDER BY lower(btrim(source.tag)), source.ordinal
                ) AS normalized
            )
            WHERE f.tags IS NOT NULL;

            UPDATE public.directories AS d
            SET tags = (
                SELECT jsonb_agg(to_jsonb(normalized.tag) ORDER BY normalized.ordinal)
                FROM (
                    SELECT DISTINCT ON (lower(btrim(source.tag)))
                        btrim(source.tag) AS tag, source.ordinal
                    FROM (
                        SELECT value AS tag, ordinal
                        FROM jsonb_array_elements_text(
                            CASE
                                WHEN jsonb_typeof(d.tags) = 'array' THEN d.tags
                                WHEN jsonb_typeof(d.tags) = 'object'
                                    THEN COALESCE(d.tags->'tags', d.tags->'items', '[]'::jsonb)
                                ELSE '[]'::jsonb
                            END
                        ) WITH ORDINALITY AS old_tags(value, ordinal)
                        UNION ALL
                        SELECT 'favorite', 2147483647::bigint
                        WHERE jsonb_typeof(d.tags) = 'object'
                          AND COALESCE((d.tags->>'favorite')::boolean, FALSE)
                    ) AS source
                    WHERE btrim(source.tag) <> ''
                    ORDER BY lower(btrim(source.tag)), source.ordinal
                ) AS normalized
            )
            WHERE d.tags IS NOT NULL;

            DO $tag_array_constraints$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_constraint
                    WHERE conrelid = 'public.files'::regclass
                      AND conname = 'ck_files_tags_nullable_array'
                ) THEN
                    ALTER TABLE public.files ADD CONSTRAINT ck_files_tags_nullable_array
                        CHECK (tags IS NULL OR jsonb_typeof(tags) = 'array') NOT VALID;
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_constraint
                    WHERE conrelid = 'public.directories'::regclass
                      AND conname = 'ck_directories_tags_nullable_array'
                ) THEN
                    ALTER TABLE public.directories ADD CONSTRAINT ck_directories_tags_nullable_array
                        CHECK (tags IS NULL OR jsonb_typeof(tags) = 'array') NOT VALID;
                END IF;
            END;
            $tag_array_constraints$;

            ALTER TABLE public.files VALIDATE CONSTRAINT ck_files_tags_nullable_array;
            ALTER TABLE public.directories VALIDATE CONSTRAINT ck_directories_tags_nullable_array;

            DROP INDEX IF EXISTS public.idx_files_favorite;
            DROP INDEX IF EXISTS public.idx_directories_favorite;
            CREATE INDEX IF NOT EXISTS idx_files_favorite_tags
                ON public.files (username, modified_at DESC)
                WHERE tags @> '["favorite"]'::jsonb;
            CREATE INDEX IF NOT EXISTS idx_directories_favorite_tags
                ON public.directories (username, modified_at DESC)
                WHERE tags @> '["favorite"]'::jsonb;

            CREATE INDEX IF NOT EXISTS idx_files_directory_id
                ON public.files (directory_id);
            DROP INDEX IF EXISTS public.idx_files_tags;
            DROP INDEX IF EXISTS public.idx_directories_tags;
            DROP INDEX IF EXISTS public.idx_files_last_opened;
        """)
        connection.commit()



except Exception as e:
    from core.storage import Database
    from core.utils import sanitize_sensitive_urls, write_log

    write_log(
        "ERROR",
        Database,
        "DATABASE INIT",
        "server",
        f"PostgreSQL connection or schema initialization failed: {type(e).__name__}: "
        f"{sanitize_sensitive_urls(str(e))[:300]}",
    )
    raise
