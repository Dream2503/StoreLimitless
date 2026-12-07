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
                  AND typname = 'jsonb' AND attnotnull AND atthasdef
            )
            AND EXISTS (
                SELECT 1 FROM relations
                WHERE relname = 'file_links' AND relrowsecurity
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


def _directory_count_schema_ready(connection) -> bool:
    row = connection.execute(
        """
        SELECT
            4 = (
                SELECT count(*)
                FROM pg_catalog.pg_attribute AS a
                JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
                JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
                WHERE n.nspname = 'public'
                  AND (
                      (c.relname = 'users' AND a.attname IN ('home_directory_count', 'home_file_count'))
                      OR (c.relname = 'directories' AND a.attname IN ('directory_count', 'file_count'))
                  )
                  AND a.attnum > 0 AND NOT a.attisdropped
                  AND t.typname = 'int4' AND a.attnotnull AND a.atthasdef
            ) AS columns_ready,
            3 = (
                SELECT count(*)
                FROM pg_catalog.pg_trigger AS t
                JOIN pg_catalog.pg_class AS c ON c.oid = t.tgrelid
                JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND NOT t.tgisinternal
                  AND t.tgname IN (
                      'directories_maintain_parent_count',
                      'files_maintain_directory_file_count',
                      'directories_sync_user_home_counts'
                  )
            ) AS triggers_ready;
        """
    ).fetchone()
    return bool(row and row["columns_ready"] and row["triggers_ready"])


def _ensure_directory_count_schema(connection) -> None:
    if _directory_count_schema_ready(connection):
        return
    connection.execute("SELECT pg_advisory_xact_lock(1968347107);")
    if _directory_count_schema_ready(connection):
        return
    connection.execute(
        """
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
            -- Immediate, active child counts. The hidden clipboard file is excluded from visible file totals.
            ALTER TABLE public.users
                ADD COLUMN IF NOT EXISTS home_directory_count INTEGER NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS home_file_count INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE public.directories
                ADD COLUMN IF NOT EXISTS directory_count INTEGER NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS file_count INTEGER NOT NULL DEFAULT 0;
            
            INSERT INTO public.directories (path, modified_at, deleted_at, username)
            SELECT '/home', NOW(), NULL, u.username
            FROM public.users AS u
            WHERE NOT EXISTS (
                SELECT 1 FROM public.directories AS h
                WHERE h.username = u.username AND h.path = '/home'
            )
            ON CONFLICT (path, username) DO NOTHING;
            
            -- Separate scalar subqueries avoid multiplying folder and file rows. Counts are never recursive.
            UPDATE public.directories AS p
            SET directory_count = (
                    SELECT COUNT(*)::INTEGER FROM public.directories AS c
                    WHERE c.username = p.username AND c.deleted_at IS NULL
                      AND regexp_replace(c.path, '/[^/]+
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
                description  TEXT,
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
                links JSONB NOT NULL DEFAULT '[]'::jsonb,
                CONSTRAINT file_links_file_id_fkey
                    FOREIGN KEY (file_id) REFERENCES public.files(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT file_links_links_array_check
                    CHECK (jsonb_typeof(links) = 'array')
            );

            -- Move legacy inline chunk references into the one-to-one file_links table.
            -- Existing JSONB pairs are retained verbatim; legacy text[] references
            -- become ordered [message_reference, null] pairs.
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
                    INSERT INTO public.file_links (file_id, links)
                    SELECT id, COALESCE(links, '[]'::jsonb)
                    FROM public.files
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IN ('_text', '_varchar') THEN
                    INSERT INTO public.file_links (file_id, links)
                    SELECT f.id,
                           COALESCE(
                               (
                                   SELECT jsonb_agg(
                                       jsonb_build_array(source_link, NULL::text)
                                       ORDER BY source_order
                                   )
                                   FROM unnest(f.links) WITH ORDINALITY AS source(source_link, source_order)
                               ),
                               '[]'::jsonb
                           )
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IS NOT NULL THEN
                    RAISE EXCEPTION 'Unsupported files.links type: %', links_type;
                END IF;

                INSERT INTO public.file_links (file_id, links)
                SELECT id, '[]'::jsonb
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
        description_ready = """SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname='files' AND a.attname='description' AND a.attnum>0 AND NOT a.attisdropped) AS ready"""
        if not connection.execute(description_ready).fetchone()["ready"]:
            connection.execute("SELECT pg_advisory_xact_lock(1968347106)")
            if not connection.execute(description_ready).fetchone()["ready"]:
                connection.execute("ALTER TABLE public.files ADD COLUMN IF NOT EXISTS description TEXT")
        _ensure_session_schema(connection)
        _ensure_directory_count_schema(connection)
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
, '') = p.path
                ),
                file_count = (
                    SELECT COUNT(*)::INTEGER FROM public.files AS f
                    WHERE f.directory_id = p.id AND f.deleted_at IS NULL
                      AND f.name <> '.clipboard.json'
                );
            
            UPDATE public.users AS u
            SET home_directory_count = h.directory_count,
                home_file_count = h.file_count
            FROM public.directories AS h
            WHERE h.username = u.username AND h.path = '/home';
            
            CREATE OR REPLACE FUNCTION public.storelimitless_adjust_parent_directory_count(
                p_username TEXT, p_parent_path TEXT, p_delta INTEGER
            )
            RETURNS VOID LANGUAGE SQL
            SET search_path = pg_catalog, public
            AS $function$
                UPDATE public.directories
                SET directory_count = directory_count + p_delta
                WHERE username = p_username AND path = p_parent_path;
            $function$;
            
            CREATE OR REPLACE FUNCTION public.storelimitless_adjust_parent_file_count(
                p_directory_id BIGINT, p_delta INTEGER
            )
            RETURNS VOID LANGUAGE SQL
            SET search_path = pg_catalog, public
            AS $function$
                UPDATE public.directories
                SET file_count = file_count + p_delta
                WHERE id = p_directory_id;
            $function$;
            
            CREATE OR REPLACE FUNCTION public.storelimitless_maintain_directory_parent_count()
            RETURNS TRIGGER LANGUAGE plpgsql
            SET search_path = pg_catalog, public
            AS $function$
            DECLARE
                old_parent_path TEXT;
                new_parent_path TEXT;
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.deleted_at IS NULL THEN
                        new_parent_path := regexp_replace(NEW.path, '/[^/]+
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
                description  TEXT,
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
                links JSONB NOT NULL DEFAULT '[]'::jsonb,
                CONSTRAINT file_links_file_id_fkey
                    FOREIGN KEY (file_id) REFERENCES public.files(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT file_links_links_array_check
                    CHECK (jsonb_typeof(links) = 'array')
            );

            -- Move legacy inline chunk references into the one-to-one file_links table.
            -- Existing JSONB pairs are retained verbatim; legacy text[] references
            -- become ordered [message_reference, null] pairs.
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
                    INSERT INTO public.file_links (file_id, links)
                    SELECT id, COALESCE(links, '[]'::jsonb)
                    FROM public.files
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IN ('_text', '_varchar') THEN
                    INSERT INTO public.file_links (file_id, links)
                    SELECT f.id,
                           COALESCE(
                               (
                                   SELECT jsonb_agg(
                                       jsonb_build_array(source_link, NULL::text)
                                       ORDER BY source_order
                                   )
                                   FROM unnest(f.links) WITH ORDINALITY AS source(source_link, source_order)
                               ),
                               '[]'::jsonb
                           )
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IS NOT NULL THEN
                    RAISE EXCEPTION 'Unsupported files.links type: %', links_type;
                END IF;

                INSERT INTO public.file_links (file_id, links)
                SELECT id, '[]'::jsonb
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
        description_ready = """SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname='files' AND a.attname='description' AND a.attnum>0 AND NOT a.attisdropped) AS ready"""
        if not connection.execute(description_ready).fetchone()["ready"]:
            connection.execute("SELECT pg_advisory_xact_lock(1968347106)")
            if not connection.execute(description_ready).fetchone()["ready"]:
                connection.execute("ALTER TABLE public.files ADD COLUMN IF NOT EXISTS description TEXT")
        _ensure_session_schema(connection)
        _ensure_directory_count_schema(connection)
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
, '');
                        PERFORM public.storelimitless_adjust_parent_directory_count(NEW.username, new_parent_path, 1);
                    END IF;
                    RETURN NULL;
                ELSIF TG_OP = 'DELETE' THEN
                    IF OLD.deleted_at IS NULL THEN
                        old_parent_path := regexp_replace(OLD.path, '/[^/]+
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
                description  TEXT,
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
                links JSONB NOT NULL DEFAULT '[]'::jsonb,
                CONSTRAINT file_links_file_id_fkey
                    FOREIGN KEY (file_id) REFERENCES public.files(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT file_links_links_array_check
                    CHECK (jsonb_typeof(links) = 'array')
            );

            -- Move legacy inline chunk references into the one-to-one file_links table.
            -- Existing JSONB pairs are retained verbatim; legacy text[] references
            -- become ordered [message_reference, null] pairs.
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
                    INSERT INTO public.file_links (file_id, links)
                    SELECT id, COALESCE(links, '[]'::jsonb)
                    FROM public.files
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IN ('_text', '_varchar') THEN
                    INSERT INTO public.file_links (file_id, links)
                    SELECT f.id,
                           COALESCE(
                               (
                                   SELECT jsonb_agg(
                                       jsonb_build_array(source_link, NULL::text)
                                       ORDER BY source_order
                                   )
                                   FROM unnest(f.links) WITH ORDINALITY AS source(source_link, source_order)
                               ),
                               '[]'::jsonb
                           )
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IS NOT NULL THEN
                    RAISE EXCEPTION 'Unsupported files.links type: %', links_type;
                END IF;

                INSERT INTO public.file_links (file_id, links)
                SELECT id, '[]'::jsonb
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
        description_ready = """SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname='files' AND a.attname='description' AND a.attnum>0 AND NOT a.attisdropped) AS ready"""
        if not connection.execute(description_ready).fetchone()["ready"]:
            connection.execute("SELECT pg_advisory_xact_lock(1968347106)")
            if not connection.execute(description_ready).fetchone()["ready"]:
                connection.execute("ALTER TABLE public.files ADD COLUMN IF NOT EXISTS description TEXT")
        _ensure_session_schema(connection)
        _ensure_directory_count_schema(connection)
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
, '');
                        PERFORM public.storelimitless_adjust_parent_directory_count(OLD.username, old_parent_path, -1);
                    END IF;
                    RETURN NULL;
                END IF;
            
                old_parent_path := regexp_replace(OLD.path, '/[^/]+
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
                description  TEXT,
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
                links JSONB NOT NULL DEFAULT '[]'::jsonb,
                CONSTRAINT file_links_file_id_fkey
                    FOREIGN KEY (file_id) REFERENCES public.files(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT file_links_links_array_check
                    CHECK (jsonb_typeof(links) = 'array')
            );

            -- Move legacy inline chunk references into the one-to-one file_links table.
            -- Existing JSONB pairs are retained verbatim; legacy text[] references
            -- become ordered [message_reference, null] pairs.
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
                    INSERT INTO public.file_links (file_id, links)
                    SELECT id, COALESCE(links, '[]'::jsonb)
                    FROM public.files
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IN ('_text', '_varchar') THEN
                    INSERT INTO public.file_links (file_id, links)
                    SELECT f.id,
                           COALESCE(
                               (
                                   SELECT jsonb_agg(
                                       jsonb_build_array(source_link, NULL::text)
                                       ORDER BY source_order
                                   )
                                   FROM unnest(f.links) WITH ORDINALITY AS source(source_link, source_order)
                               ),
                               '[]'::jsonb
                           )
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IS NOT NULL THEN
                    RAISE EXCEPTION 'Unsupported files.links type: %', links_type;
                END IF;

                INSERT INTO public.file_links (file_id, links)
                SELECT id, '[]'::jsonb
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
        description_ready = """SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname='files' AND a.attname='description' AND a.attnum>0 AND NOT a.attisdropped) AS ready"""
        if not connection.execute(description_ready).fetchone()["ready"]:
            connection.execute("SELECT pg_advisory_xact_lock(1968347106)")
            if not connection.execute(description_ready).fetchone()["ready"]:
                connection.execute("ALTER TABLE public.files ADD COLUMN IF NOT EXISTS description TEXT")
        _ensure_session_schema(connection)
        _ensure_directory_count_schema(connection)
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
, '');
                new_parent_path := regexp_replace(NEW.path, '/[^/]+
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
                description  TEXT,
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
                links JSONB NOT NULL DEFAULT '[]'::jsonb,
                CONSTRAINT file_links_file_id_fkey
                    FOREIGN KEY (file_id) REFERENCES public.files(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT file_links_links_array_check
                    CHECK (jsonb_typeof(links) = 'array')
            );

            -- Move legacy inline chunk references into the one-to-one file_links table.
            -- Existing JSONB pairs are retained verbatim; legacy text[] references
            -- become ordered [message_reference, null] pairs.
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
                    INSERT INTO public.file_links (file_id, links)
                    SELECT id, COALESCE(links, '[]'::jsonb)
                    FROM public.files
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IN ('_text', '_varchar') THEN
                    INSERT INTO public.file_links (file_id, links)
                    SELECT f.id,
                           COALESCE(
                               (
                                   SELECT jsonb_agg(
                                       jsonb_build_array(source_link, NULL::text)
                                       ORDER BY source_order
                                   )
                                   FROM unnest(f.links) WITH ORDINALITY AS source(source_link, source_order)
                               ),
                               '[]'::jsonb
                           )
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IS NOT NULL THEN
                    RAISE EXCEPTION 'Unsupported files.links type: %', links_type;
                END IF;

                INSERT INTO public.file_links (file_id, links)
                SELECT id, '[]'::jsonb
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
        description_ready = """SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname='files' AND a.attname='description' AND a.attnum>0 AND NOT a.attisdropped) AS ready"""
        if not connection.execute(description_ready).fetchone()["ready"]:
            connection.execute("SELECT pg_advisory_xact_lock(1968347106)")
            if not connection.execute(description_ready).fetchone()["ready"]:
                connection.execute("ALTER TABLE public.files ADD COLUMN IF NOT EXISTS description TEXT")
        _ensure_session_schema(connection)
        _ensure_directory_count_schema(connection)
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
, '');
                IF OLD.deleted_at IS NULL AND (
                    NEW.deleted_at IS NOT NULL
                    OR OLD.username IS DISTINCT FROM NEW.username
                    OR old_parent_path IS DISTINCT FROM new_parent_path
                ) THEN
                    PERFORM public.storelimitless_adjust_parent_directory_count(OLD.username, old_parent_path, -1);
                END IF;
                IF NEW.deleted_at IS NULL AND (
                    OLD.deleted_at IS NOT NULL
                    OR OLD.username IS DISTINCT FROM NEW.username
                    OR old_parent_path IS DISTINCT FROM new_parent_path
                ) THEN
                    PERFORM public.storelimitless_adjust_parent_directory_count(NEW.username, new_parent_path, 1);
                END IF;
                RETURN NULL;
            END;
            $function$;
            
            CREATE OR REPLACE FUNCTION public.storelimitless_maintain_directory_file_count()
            RETURNS TRIGGER LANGUAGE plpgsql
            SET search_path = pg_catalog, public
            AS $function$
            DECLARE
                old_visible BOOLEAN;
                new_visible BOOLEAN;
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.deleted_at IS NULL AND NEW.name <> '.clipboard.json' THEN
                        PERFORM public.storelimitless_adjust_parent_file_count(NEW.directory_id, 1);
                    END IF;
                    RETURN NULL;
                ELSIF TG_OP = 'DELETE' THEN
                    IF OLD.deleted_at IS NULL AND OLD.name <> '.clipboard.json' THEN
                        PERFORM public.storelimitless_adjust_parent_file_count(OLD.directory_id, -1);
                    END IF;
                    RETURN NULL;
                END IF;
            
                old_visible := OLD.deleted_at IS NULL AND OLD.name <> '.clipboard.json';
                new_visible := NEW.deleted_at IS NULL AND NEW.name <> '.clipboard.json';
                IF old_visible AND (NOT new_visible OR OLD.directory_id IS DISTINCT FROM NEW.directory_id) THEN
                    PERFORM public.storelimitless_adjust_parent_file_count(OLD.directory_id, -1);
                END IF;
                IF new_visible AND (NOT old_visible OR OLD.directory_id IS DISTINCT FROM NEW.directory_id) THEN
                    PERFORM public.storelimitless_adjust_parent_file_count(NEW.directory_id, 1);
                END IF;
                RETURN NULL;
            END;
            $function$;
            
            CREATE OR REPLACE FUNCTION public.storelimitless_sync_user_home_counts()
            RETURNS TRIGGER LANGUAGE plpgsql
            SET search_path = pg_catalog, public
            AS $function$
            BEGIN
                IF NEW.path = '/home' THEN
                    UPDATE public.users
                    SET home_directory_count = NEW.directory_count,
                        home_file_count = NEW.file_count
                    WHERE username = NEW.username
                      AND (
                          home_directory_count IS DISTINCT FROM NEW.directory_count
                          OR home_file_count IS DISTINCT FROM NEW.file_count
                      );
                END IF;
                RETURN NULL;
            END;
            $function$;
            
            DROP TRIGGER IF EXISTS directories_maintain_parent_count ON public.directories;
            CREATE TRIGGER directories_maintain_parent_count
            AFTER INSERT OR DELETE OR UPDATE OF path, username, deleted_at
            ON public.directories FOR EACH ROW
            EXECUTE FUNCTION public.storelimitless_maintain_directory_parent_count();
            
            DROP TRIGGER IF EXISTS files_maintain_directory_file_count ON public.files;
            CREATE TRIGGER files_maintain_directory_file_count
            AFTER INSERT OR DELETE OR UPDATE OF directory_id, deleted_at, name
            ON public.files FOR EACH ROW
            EXECUTE FUNCTION public.storelimitless_maintain_directory_file_count();
            
            DROP TRIGGER IF EXISTS directories_sync_user_home_counts ON public.directories;
            CREATE TRIGGER directories_sync_user_home_counts
            AFTER UPDATE OF directory_count, file_count ON public.directories
            FOR EACH ROW
            WHEN (
                OLD.directory_count IS DISTINCT FROM NEW.directory_count
                OR OLD.file_count IS DISTINCT FROM NEW.file_count
            )
            EXECUTE FUNCTION public.storelimitless_sync_user_home_counts();
            
            DO $verify$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM public.directories AS p
                    WHERE p.directory_count <> (
                        SELECT COUNT(*)::INTEGER FROM public.directories AS c
                        WHERE c.username = p.username AND c.deleted_at IS NULL
                          AND regexp_replace(c.path, '/[^/]+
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
                description  TEXT,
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
                links JSONB NOT NULL DEFAULT '[]'::jsonb,
                CONSTRAINT file_links_file_id_fkey
                    FOREIGN KEY (file_id) REFERENCES public.files(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT file_links_links_array_check
                    CHECK (jsonb_typeof(links) = 'array')
            );

            -- Move legacy inline chunk references into the one-to-one file_links table.
            -- Existing JSONB pairs are retained verbatim; legacy text[] references
            -- become ordered [message_reference, null] pairs.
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
                    INSERT INTO public.file_links (file_id, links)
                    SELECT id, COALESCE(links, '[]'::jsonb)
                    FROM public.files
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IN ('_text', '_varchar') THEN
                    INSERT INTO public.file_links (file_id, links)
                    SELECT f.id,
                           COALESCE(
                               (
                                   SELECT jsonb_agg(
                                       jsonb_build_array(source_link, NULL::text)
                                       ORDER BY source_order
                                   )
                                   FROM unnest(f.links) WITH ORDINALITY AS source(source_link, source_order)
                               ),
                               '[]'::jsonb
                           )
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IS NOT NULL THEN
                    RAISE EXCEPTION 'Unsupported files.links type: %', links_type;
                END IF;

                INSERT INTO public.file_links (file_id, links)
                SELECT id, '[]'::jsonb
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
        description_ready = """SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname='files' AND a.attname='description' AND a.attnum>0 AND NOT a.attisdropped) AS ready"""
        if not connection.execute(description_ready).fetchone()["ready"]:
            connection.execute("SELECT pg_advisory_xact_lock(1968347106)")
            if not connection.execute(description_ready).fetchone()["ready"]:
                connection.execute("ALTER TABLE public.files ADD COLUMN IF NOT EXISTS description TEXT")
        _ensure_session_schema(connection)
        _ensure_directory_count_schema(connection)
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
, '') = p.path
                    )
                    OR p.file_count <> (
                        SELECT COUNT(*)::INTEGER FROM public.files AS f
                        WHERE f.directory_id = p.id AND f.deleted_at IS NULL
                          AND f.name <> '.clipboard.json'
                    )
                ) THEN
                    RAISE EXCEPTION 'StoreLimitless directory count backfill verification failed';
                END IF;
                IF EXISTS (
                    SELECT 1 FROM public.users AS u
                    LEFT JOIN public.directories AS h ON h.username = u.username AND h.path = '/home'
                    WHERE h.id IS NULL
                       OR u.home_directory_count IS DISTINCT FROM h.directory_count
                       OR u.home_file_count IS DISTINCT FROM h.file_count
                ) THEN
                    RAISE EXCEPTION 'StoreLimitless Home counter synchronization verification failed';
                END IF;
            END;
            $verify$;
            
            COMMENT ON COLUMN public.users.home_directory_count IS
                'Active immediate child directories in /home; excludes descendants.';
            COMMENT ON COLUMN public.users.home_file_count IS
                'Active immediate visible files in /home; excludes descendants and the internal clipboard file.';
            COMMENT ON COLUMN public.directories.directory_count IS
                'Active immediate child directories; excludes descendants.';
            COMMENT ON COLUMN public.directories.file_count IS
                'Active immediate visible files; excludes descendants and the internal clipboard file.'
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
                description  TEXT,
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
                links JSONB NOT NULL DEFAULT '[]'::jsonb,
                CONSTRAINT file_links_file_id_fkey
                    FOREIGN KEY (file_id) REFERENCES public.files(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT file_links_links_array_check
                    CHECK (jsonb_typeof(links) = 'array')
            );

            -- Move legacy inline chunk references into the one-to-one file_links table.
            -- Existing JSONB pairs are retained verbatim; legacy text[] references
            -- become ordered [message_reference, null] pairs.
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
                    INSERT INTO public.file_links (file_id, links)
                    SELECT id, COALESCE(links, '[]'::jsonb)
                    FROM public.files
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IN ('_text', '_varchar') THEN
                    INSERT INTO public.file_links (file_id, links)
                    SELECT f.id,
                           COALESCE(
                               (
                                   SELECT jsonb_agg(
                                       jsonb_build_array(source_link, NULL::text)
                                       ORDER BY source_order
                                   )
                                   FROM unnest(f.links) WITH ORDINALITY AS source(source_link, source_order)
                               ),
                               '[]'::jsonb
                           )
                    FROM public.files AS f
                    ON CONFLICT (file_id) DO UPDATE SET links = EXCLUDED.links;
                    ALTER TABLE public.files DROP COLUMN links;
                ELSIF links_type IS NOT NULL THEN
                    RAISE EXCEPTION 'Unsupported files.links type: %', links_type;
                END IF;

                INSERT INTO public.file_links (file_id, links)
                SELECT id, '[]'::jsonb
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
        description_ready = """SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname='files' AND a.attname='description' AND a.attnum>0 AND NOT a.attisdropped) AS ready"""
        if not connection.execute(description_ready).fetchone()["ready"]:
            connection.execute("SELECT pg_advisory_xact_lock(1968347106)")
            if not connection.execute(description_ready).fetchone()["ready"]:
                connection.execute("ALTER TABLE public.files ADD COLUMN IF NOT EXISTS description TEXT")
        _ensure_session_schema(connection)
        _ensure_directory_count_schema(connection)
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
