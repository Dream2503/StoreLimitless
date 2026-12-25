-- Move all preview metadata out of files.description and remove physical count columns.
-- Directory archive ZIP manifests own per-directory counts; users.statistics owns
-- the four account-level counters as one JSONB value.
BEGIN;
SET LOCAL lock_timeout = '10s';
SET LOCAL statement_timeout = '120s';

-- Remove legacy counter triggers before dropping the columns they reference.
DO $drop_legacy_count_triggers$
DECLARE
    item RECORD;
BEGIN
    FOR item IN
        SELECT ns.nspname AS schema_name, rel.relname AS table_name, trg.tgname AS trigger_name
        FROM pg_catalog.pg_trigger AS trg
        JOIN pg_catalog.pg_class AS rel ON rel.oid = trg.tgrelid
        JOIN pg_catalog.pg_namespace AS ns ON ns.oid = rel.relnamespace
        JOIN pg_catalog.pg_proc AS proc ON proc.oid = trg.tgfoid
        WHERE NOT trg.tgisinternal
          AND ns.nspname = 'public'
          AND rel.relname IN ('directories', 'files', 'users', 'file_links')
          AND (
              proc.prosrc ILIKE '%directory_count%'
              OR proc.prosrc ILIKE '%home_directory_count%'
              OR proc.prosrc ILIKE '%home_file_count%'
              OR proc.prosrc ILIKE '%favorite_file_count%'
              OR proc.prosrc ILIKE '%favorite_folder_count%'
              OR proc.prosrc ILIKE '%storelimitless_reconcile_directory_counts%'
          )
    LOOP
        EXECUTE format(
            'DROP TRIGGER IF EXISTS %I ON %I.%I',
            item.trigger_name, item.schema_name, item.table_name
        );
    END LOOP;
END;
$drop_legacy_count_triggers$;

DO $drop_legacy_tree_functions$
DECLARE
    item RECORD;
BEGIN
    FOR item IN
        SELECT proc.oid::regprocedure AS signature
        FROM pg_catalog.pg_proc AS proc
        JOIN pg_catalog.pg_namespace AS ns ON ns.oid = proc.pronamespace
        WHERE ns.nspname = 'public'
          AND proc.proname IN (
              'storelimitless_reconcile_directory_counts',
              'storelimitless_move_directory_tree',
              'storelimitless_delete_directory_tree'
          )
        ORDER BY CASE proc.proname
            WHEN 'storelimitless_move_directory_tree' THEN 1
            WHEN 'storelimitless_delete_directory_tree' THEN 2
            ELSE 3
        END
    LOOP
        EXECUTE format('DROP FUNCTION %s', item.signature);
    END LOOP;
END;
$drop_legacy_tree_functions$;

-- Preserve existing counters in JSONB before removing their physical columns.
ALTER TABLE public.users
    ADD COLUMN IF NOT EXISTS statistics JSONB NOT NULL DEFAULT
    '{"home":{"directory_count":0,"file_count":0},"favorites":{"file_count":0,"directory_count":0}}'::jsonb;

ALTER TABLE public.directories
    ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT
    '{"schema_version":2,"status":"empty","generation":0,"archives":[]}'::jsonb;

CREATE OR REPLACE FUNCTION public.storelimitless_refresh_user_statistics(p_username TEXT)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $refresh_user_statistics$
DECLARE
    home_id BIGINT;
    home_directories BIGINT := 0;
    home_files BIGINT := 0;
    favorite_files BIGINT := 0;
    favorite_directories BIGINT := 0;
BEGIN
    SELECT id INTO home_id
    FROM public.directories
    WHERE username = p_username AND path = '/home' AND deleted_at IS NULL
    LIMIT 1;

    SELECT count(*) INTO home_directories
    FROM public.directories
    WHERE username = p_username
      AND deleted_at IS NULL
      AND left(path, 6) = '/home/'
      AND strpos(substr(path, 7), '/') = 0;

    IF home_id IS NOT NULL THEN
        SELECT count(*) INTO home_files
        FROM public.files
        WHERE username = p_username
          AND directory_id = home_id
          AND deleted_at IS NULL
          AND name NOT IN ('.clipboard.json', '.__folder__');
    END IF;

    SELECT count(*) INTO favorite_files
    FROM public.files
    WHERE username = p_username
      AND deleted_at IS NULL
      AND name NOT IN ('.clipboard.json', '.__folder__')
      AND COALESCE(tags, '[]'::jsonb) @> '["favorite"]'::jsonb;

    SELECT count(*) INTO favorite_directories
    FROM public.directories
    WHERE username = p_username
      AND deleted_at IS NULL
      AND COALESCE(tags, '[]'::jsonb) @> '["favorite"]'::jsonb;

    UPDATE public.users
    SET statistics = jsonb_build_object(
        'home', jsonb_build_object(
            'directory_count', home_directories,
            'file_count', home_files
        ),
        'favorites', jsonb_build_object(
            'file_count', favorite_files,
            'directory_count', favorite_directories
        )
    )
    WHERE username = p_username;
END;
$refresh_user_statistics$;

CREATE OR REPLACE FUNCTION public.storelimitless_refresh_user_statistics_trigger()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $refresh_user_statistics_trigger$
BEGIN
    IF current_setting('storelimitless.skip_user_statistics', TRUE) = 'on' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END IF;

    IF TG_OP = 'DELETE' THEN
        PERFORM public.storelimitless_refresh_user_statistics(OLD.username);
        RETURN OLD;
    ELSIF TG_OP = 'INSERT' THEN
        PERFORM public.storelimitless_refresh_user_statistics(NEW.username);
        RETURN NEW;
    END IF;

    IF NEW.username IS DISTINCT FROM OLD.username THEN
        PERFORM public.storelimitless_refresh_user_statistics(OLD.username);
    END IF;
    PERFORM public.storelimitless_refresh_user_statistics(NEW.username);
    RETURN NEW;
END;
$refresh_user_statistics_trigger$;

DROP TRIGGER IF EXISTS trg_storelimitless_user_stats_files ON public.files;
DROP TRIGGER IF EXISTS trg_storelimitless_user_stats_directories ON public.directories;

CREATE TRIGGER trg_storelimitless_user_stats_files
AFTER INSERT OR DELETE OR UPDATE OF username, directory_id, deleted_at, tags, name ON public.files
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_refresh_user_statistics_trigger();

CREATE TRIGGER trg_storelimitless_user_stats_directories
AFTER INSERT OR DELETE OR UPDATE OF username, path, deleted_at, tags ON public.directories
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_refresh_user_statistics_trigger();

-- Any content/tree mutation invalidates the affected directory's derived ZIP pointer.
CREATE OR REPLACE FUNCTION public.storelimitless_invalidate_directory_preview_metadata()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $invalidate_directory_preview_metadata$
DECLARE
    parent_path TEXT;
BEGIN
    IF TG_TABLE_NAME = 'files' THEN
        IF TG_OP <> 'INSERT' THEN
            IF OLD.name NOT IN ('.clipboard.json', '.__folder__') THEN
                UPDATE public.directories
                SET metadata = jsonb_set(
                    COALESCE(metadata, '{"schema_version":2,"generation":0,"archives":[]}'::jsonb),
                    '{status}', '"stale"'::jsonb, TRUE
                )
                WHERE id = OLD.directory_id;
            END IF;
        END IF;
        IF TG_OP <> 'DELETE' THEN
            IF NEW.name NOT IN ('.clipboard.json', '.__folder__') THEN
                UPDATE public.directories
                SET metadata = jsonb_set(
                    COALESCE(metadata, '{"schema_version":2,"generation":0,"archives":[]}'::jsonb),
                    '{status}', '"stale"'::jsonb, TRUE
                )
                WHERE id = NEW.directory_id;
            END IF;
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END IF;

    IF TG_OP = 'UPDATE' AND NEW.path IS DISTINCT FROM OLD.path THEN
        -- A subtree rewrite fires once per changed directory row. Its contents
        -- move with it, so invalidate the archive pointer on every directory
        -- whose path changes, including descendants that contain files.
        UPDATE public.directories
        SET metadata = jsonb_set(
            COALESCE(metadata, '{"schema_version":2,"generation":0,"archives":[]}'::jsonb),
            '{status}', '"stale"'::jsonb, TRUE
        )
        WHERE id = NEW.id;
        parent_path := regexp_replace(OLD.path, '/[^/]+

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$invalidate_directory_preview_metadata$;

DROP TRIGGER IF EXISTS trg_storelimitless_invalidate_file_preview_metadata ON public.files;
DROP TRIGGER IF EXISTS trg_storelimitless_invalidate_directory_preview_metadata ON public.directories;

CREATE TRIGGER trg_storelimitless_invalidate_file_preview_metadata
AFTER INSERT OR DELETE OR UPDATE OF directory_id, name, type, size, modified_at, deleted_at
ON public.files
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_invalidate_directory_preview_metadata();

CREATE TRIGGER trg_storelimitless_invalidate_directory_preview_metadata
AFTER INSERT OR DELETE OR UPDATE OF path, deleted_at
ON public.directories
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_invalidate_directory_preview_metadata();

-- Keep subtree rename/move atomic, but no longer maintain denormalized counters.
CREATE FUNCTION public.storelimitless_move_directory_tree(
    p_username TEXT, p_directory_id BIGINT, p_new_path TEXT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $move_directory_tree$
DECLARE
    old_path TEXT;
    parent_path TEXT;
BEGIN
    SELECT path INTO old_path
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username AND deleted_at IS NULL
    FOR UPDATE;

    IF old_path IS NULL THEN
        RAISE EXCEPTION 'Directory no longer exists';
    END IF;
    IF old_path = '/home' THEN
        RAISE EXCEPTION 'The Home directory cannot be moved or renamed';
    END IF;
    IF p_new_path IS NULL OR p_new_path !~ '^/home/.+' THEN
        RAISE EXCEPTION 'Destination path must be inside /home';
    END IF;
    IF p_new_path = old_path THEN
        RETURN;
    END IF;
    IF left(p_new_path, length(old_path) + 1) = old_path || '/' THEN
        RAISE EXCEPTION 'A directory cannot be moved into its own subtree';
    END IF;

    parent_path := regexp_replace(p_new_path, '/[^/]+$', '');
    PERFORM id
    FROM public.directories
    WHERE username = p_username AND path = parent_path AND deleted_at IS NULL
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Destination parent directory does not exist';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM public.directories AS destination
        WHERE destination.username = p_username
          AND destination.deleted_at IS NULL
          AND (
              destination.path = p_new_path
              OR left(destination.path, length(p_new_path) + 1) = p_new_path || '/'
          )
          AND NOT (
              destination.path = old_path
              OR left(destination.path, length(old_path) + 1) = old_path || '/'
          )
    ) THEN
        RAISE EXCEPTION 'Destination directory path already exists';
    END IF;

    PERFORM set_config('storelimitless.skip_user_statistics', 'on', TRUE);

    UPDATE public.directories AS item
    SET path = p_new_path || substr(item.path, length(old_path) + 1),
        modified_at = now()
    WHERE item.username = p_username
      AND (
          item.path = old_path
          OR left(item.path, length(old_path) + 1) = old_path || '/'
      );

    PERFORM set_config('storelimitless.skip_user_statistics', 'off', TRUE);
    PERFORM public.storelimitless_refresh_user_statistics(p_username);
END;
$move_directory_tree$;

CREATE FUNCTION public.storelimitless_delete_directory_tree(
    p_username TEXT, p_directory_id BIGINT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $delete_directory_tree$
DECLARE
    root_path TEXT;
    subtree_ids BIGINT[];
BEGIN
    SELECT path INTO root_path
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username
    FOR UPDATE;

    IF root_path IS NULL THEN
        RETURN;
    END IF;
    IF root_path = '/home' THEN
        RAISE EXCEPTION 'The Home directory cannot be permanently deleted';
    END IF;

    SELECT array_agg(id) INTO subtree_ids
    FROM public.directories
    WHERE username = p_username
      AND (
          path = root_path
          OR left(path, length(root_path) + 1) = root_path || '/'
      );

    PERFORM set_config('storelimitless.skip_user_statistics', 'on', TRUE);

    DELETE FROM public.files
    WHERE username = p_username AND directory_id = ANY(subtree_ids);

    DELETE FROM public.directories
    WHERE username = p_username AND id = ANY(subtree_ids);

    PERFORM set_config('storelimitless.skip_user_statistics', 'off', TRUE);
    PERFORM public.storelimitless_refresh_user_statistics(p_username);
END;
$delete_directory_tree$;

-- Recompute the JSON counters once from authoritative rows, then remove old columns.
DO $refresh_all_user_statistics$
DECLARE
    account RECORD;
BEGIN
    FOR account IN SELECT username FROM public.users LOOP
        PERFORM public.storelimitless_refresh_user_statistics(account.username);
    END LOOP;
END;
$refresh_all_user_statistics$;

ALTER TABLE public.directories
    DROP COLUMN IF EXISTS directory_count,
    DROP COLUMN IF EXISTS file_count;

ALTER TABLE public.users
    DROP COLUMN IF EXISTS home_directory_count,
    DROP COLUMN IF EXISTS home_file_count,
    DROP COLUMN IF EXISTS favorite_file_count,
    DROP COLUMN IF EXISTS favorite_folder_count;

ALTER TABLE public.files
    DROP COLUMN IF EXISTS description;

COMMIT;
, '');
        UPDATE public.directories
        SET metadata = jsonb_set(
            COALESCE(metadata, '{"schema_version":2,"generation":0,"archives":[]}'::jsonb),
            '{status}', '"stale"'::jsonb, TRUE
        )
        WHERE username = OLD.username AND path = parent_path;
        parent_path := regexp_replace(NEW.path, '/[^/]+

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$invalidate_directory_preview_metadata$;

DROP TRIGGER IF EXISTS trg_storelimitless_invalidate_file_preview_metadata ON public.files;
DROP TRIGGER IF EXISTS trg_storelimitless_invalidate_directory_preview_metadata ON public.directories;

CREATE TRIGGER trg_storelimitless_invalidate_file_preview_metadata
AFTER INSERT OR DELETE OR UPDATE OF directory_id, name, type, size, modified_at, deleted_at
ON public.files
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_invalidate_directory_preview_metadata();

CREATE TRIGGER trg_storelimitless_invalidate_directory_preview_metadata
AFTER INSERT OR DELETE OR UPDATE OF path, deleted_at
ON public.directories
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_invalidate_directory_preview_metadata();

-- Keep subtree rename/move atomic, but no longer maintain denormalized counters.
CREATE FUNCTION public.storelimitless_move_directory_tree(
    p_username TEXT, p_directory_id BIGINT, p_new_path TEXT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $move_directory_tree$
DECLARE
    old_path TEXT;
    parent_path TEXT;
BEGIN
    SELECT path INTO old_path
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username AND deleted_at IS NULL
    FOR UPDATE;

    IF old_path IS NULL THEN
        RAISE EXCEPTION 'Directory no longer exists';
    END IF;
    IF old_path = '/home' THEN
        RAISE EXCEPTION 'The Home directory cannot be moved or renamed';
    END IF;
    IF p_new_path IS NULL OR p_new_path !~ '^/home/.+' THEN
        RAISE EXCEPTION 'Destination path must be inside /home';
    END IF;
    IF p_new_path = old_path THEN
        RETURN;
    END IF;
    IF left(p_new_path, length(old_path) + 1) = old_path || '/' THEN
        RAISE EXCEPTION 'A directory cannot be moved into its own subtree';
    END IF;

    parent_path := regexp_replace(p_new_path, '/[^/]+$', '');
    PERFORM id
    FROM public.directories
    WHERE username = p_username AND path = parent_path AND deleted_at IS NULL
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Destination parent directory does not exist';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM public.directories AS destination
        WHERE destination.username = p_username
          AND destination.deleted_at IS NULL
          AND (
              destination.path = p_new_path
              OR left(destination.path, length(p_new_path) + 1) = p_new_path || '/'
          )
          AND NOT (
              destination.path = old_path
              OR left(destination.path, length(old_path) + 1) = old_path || '/'
          )
    ) THEN
        RAISE EXCEPTION 'Destination directory path already exists';
    END IF;

    PERFORM set_config('storelimitless.skip_user_statistics', 'on', TRUE);

    UPDATE public.directories AS item
    SET path = p_new_path || substr(item.path, length(old_path) + 1),
        modified_at = now()
    WHERE item.username = p_username
      AND (
          item.path = old_path
          OR left(item.path, length(old_path) + 1) = old_path || '/'
      );

    PERFORM set_config('storelimitless.skip_user_statistics', 'off', TRUE);
    PERFORM public.storelimitless_refresh_user_statistics(p_username);
END;
$move_directory_tree$;

CREATE FUNCTION public.storelimitless_delete_directory_tree(
    p_username TEXT, p_directory_id BIGINT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $delete_directory_tree$
DECLARE
    root_path TEXT;
    subtree_ids BIGINT[];
BEGIN
    SELECT path INTO root_path
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username
    FOR UPDATE;

    IF root_path IS NULL THEN
        RETURN;
    END IF;
    IF root_path = '/home' THEN
        RAISE EXCEPTION 'The Home directory cannot be permanently deleted';
    END IF;

    SELECT array_agg(id) INTO subtree_ids
    FROM public.directories
    WHERE username = p_username
      AND (
          path = root_path
          OR left(path, length(root_path) + 1) = root_path || '/'
      );

    PERFORM set_config('storelimitless.skip_user_statistics', 'on', TRUE);

    DELETE FROM public.files
    WHERE username = p_username AND directory_id = ANY(subtree_ids);

    DELETE FROM public.directories
    WHERE username = p_username AND id = ANY(subtree_ids);

    PERFORM set_config('storelimitless.skip_user_statistics', 'off', TRUE);
    PERFORM public.storelimitless_refresh_user_statistics(p_username);
END;
$delete_directory_tree$;

-- Recompute the JSON counters once from authoritative rows, then remove old columns.
DO $refresh_all_user_statistics$
DECLARE
    account RECORD;
BEGIN
    FOR account IN SELECT username FROM public.users LOOP
        PERFORM public.storelimitless_refresh_user_statistics(account.username);
    END LOOP;
END;
$refresh_all_user_statistics$;

ALTER TABLE public.directories
    DROP COLUMN IF EXISTS directory_count,
    DROP COLUMN IF EXISTS file_count;

ALTER TABLE public.users
    DROP COLUMN IF EXISTS home_directory_count,
    DROP COLUMN IF EXISTS home_file_count,
    DROP COLUMN IF EXISTS favorite_file_count,
    DROP COLUMN IF EXISTS favorite_folder_count;

ALTER TABLE public.files
    DROP COLUMN IF EXISTS description;

COMMIT;
, '');
        UPDATE public.directories
        SET metadata = jsonb_set(
            COALESCE(metadata, '{"schema_version":2,"generation":0,"archives":[]}'::jsonb),
            '{status}', '"stale"'::jsonb, TRUE
        )
        WHERE username = NEW.username AND path = parent_path;
    ELSIF TG_OP = 'INSERT' THEN
        parent_path := regexp_replace(NEW.path, '/[^/]+

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$invalidate_directory_preview_metadata$;

DROP TRIGGER IF EXISTS trg_storelimitless_invalidate_file_preview_metadata ON public.files;
DROP TRIGGER IF EXISTS trg_storelimitless_invalidate_directory_preview_metadata ON public.directories;

CREATE TRIGGER trg_storelimitless_invalidate_file_preview_metadata
AFTER INSERT OR DELETE OR UPDATE OF directory_id, name, type, size, modified_at, deleted_at
ON public.files
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_invalidate_directory_preview_metadata();

CREATE TRIGGER trg_storelimitless_invalidate_directory_preview_metadata
AFTER INSERT OR DELETE OR UPDATE OF path, deleted_at
ON public.directories
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_invalidate_directory_preview_metadata();

-- Keep subtree rename/move atomic, but no longer maintain denormalized counters.
CREATE FUNCTION public.storelimitless_move_directory_tree(
    p_username TEXT, p_directory_id BIGINT, p_new_path TEXT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $move_directory_tree$
DECLARE
    old_path TEXT;
    parent_path TEXT;
BEGIN
    SELECT path INTO old_path
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username AND deleted_at IS NULL
    FOR UPDATE;

    IF old_path IS NULL THEN
        RAISE EXCEPTION 'Directory no longer exists';
    END IF;
    IF old_path = '/home' THEN
        RAISE EXCEPTION 'The Home directory cannot be moved or renamed';
    END IF;
    IF p_new_path IS NULL OR p_new_path !~ '^/home/.+' THEN
        RAISE EXCEPTION 'Destination path must be inside /home';
    END IF;
    IF p_new_path = old_path THEN
        RETURN;
    END IF;
    IF left(p_new_path, length(old_path) + 1) = old_path || '/' THEN
        RAISE EXCEPTION 'A directory cannot be moved into its own subtree';
    END IF;

    parent_path := regexp_replace(p_new_path, '/[^/]+$', '');
    PERFORM id
    FROM public.directories
    WHERE username = p_username AND path = parent_path AND deleted_at IS NULL
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Destination parent directory does not exist';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM public.directories AS destination
        WHERE destination.username = p_username
          AND destination.deleted_at IS NULL
          AND (
              destination.path = p_new_path
              OR left(destination.path, length(p_new_path) + 1) = p_new_path || '/'
          )
          AND NOT (
              destination.path = old_path
              OR left(destination.path, length(old_path) + 1) = old_path || '/'
          )
    ) THEN
        RAISE EXCEPTION 'Destination directory path already exists';
    END IF;

    PERFORM set_config('storelimitless.skip_user_statistics', 'on', TRUE);

    UPDATE public.directories AS item
    SET path = p_new_path || substr(item.path, length(old_path) + 1),
        modified_at = now()
    WHERE item.username = p_username
      AND (
          item.path = old_path
          OR left(item.path, length(old_path) + 1) = old_path || '/'
      );

    PERFORM set_config('storelimitless.skip_user_statistics', 'off', TRUE);
    PERFORM public.storelimitless_refresh_user_statistics(p_username);
END;
$move_directory_tree$;

CREATE FUNCTION public.storelimitless_delete_directory_tree(
    p_username TEXT, p_directory_id BIGINT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $delete_directory_tree$
DECLARE
    root_path TEXT;
    subtree_ids BIGINT[];
BEGIN
    SELECT path INTO root_path
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username
    FOR UPDATE;

    IF root_path IS NULL THEN
        RETURN;
    END IF;
    IF root_path = '/home' THEN
        RAISE EXCEPTION 'The Home directory cannot be permanently deleted';
    END IF;

    SELECT array_agg(id) INTO subtree_ids
    FROM public.directories
    WHERE username = p_username
      AND (
          path = root_path
          OR left(path, length(root_path) + 1) = root_path || '/'
      );

    PERFORM set_config('storelimitless.skip_user_statistics', 'on', TRUE);

    DELETE FROM public.files
    WHERE username = p_username AND directory_id = ANY(subtree_ids);

    DELETE FROM public.directories
    WHERE username = p_username AND id = ANY(subtree_ids);

    PERFORM set_config('storelimitless.skip_user_statistics', 'off', TRUE);
    PERFORM public.storelimitless_refresh_user_statistics(p_username);
END;
$delete_directory_tree$;

-- Recompute the JSON counters once from authoritative rows, then remove old columns.
DO $refresh_all_user_statistics$
DECLARE
    account RECORD;
BEGIN
    FOR account IN SELECT username FROM public.users LOOP
        PERFORM public.storelimitless_refresh_user_statistics(account.username);
    END LOOP;
END;
$refresh_all_user_statistics$;

ALTER TABLE public.directories
    DROP COLUMN IF EXISTS directory_count,
    DROP COLUMN IF EXISTS file_count;

ALTER TABLE public.users
    DROP COLUMN IF EXISTS home_directory_count,
    DROP COLUMN IF EXISTS home_file_count,
    DROP COLUMN IF EXISTS favorite_file_count,
    DROP COLUMN IF EXISTS favorite_folder_count;

ALTER TABLE public.files
    DROP COLUMN IF EXISTS description;

COMMIT;
, '');
        UPDATE public.directories
        SET metadata = jsonb_set(
            COALESCE(metadata, '{"schema_version":2,"generation":0,"archives":[]}'::jsonb),
            '{status}', '"stale"'::jsonb, TRUE
        )
        WHERE username = NEW.username AND path = parent_path;
    ELSIF TG_OP = 'DELETE' THEN
        parent_path := regexp_replace(OLD.path, '/[^/]+

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$invalidate_directory_preview_metadata$;

DROP TRIGGER IF EXISTS trg_storelimitless_invalidate_file_preview_metadata ON public.files;
DROP TRIGGER IF EXISTS trg_storelimitless_invalidate_directory_preview_metadata ON public.directories;

CREATE TRIGGER trg_storelimitless_invalidate_file_preview_metadata
AFTER INSERT OR DELETE OR UPDATE OF directory_id, name, type, size, modified_at, deleted_at
ON public.files
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_invalidate_directory_preview_metadata();

CREATE TRIGGER trg_storelimitless_invalidate_directory_preview_metadata
AFTER INSERT OR DELETE OR UPDATE OF path, deleted_at
ON public.directories
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_invalidate_directory_preview_metadata();

-- Keep subtree rename/move atomic, but no longer maintain denormalized counters.
CREATE FUNCTION public.storelimitless_move_directory_tree(
    p_username TEXT, p_directory_id BIGINT, p_new_path TEXT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $move_directory_tree$
DECLARE
    old_path TEXT;
    parent_path TEXT;
BEGIN
    SELECT path INTO old_path
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username AND deleted_at IS NULL
    FOR UPDATE;

    IF old_path IS NULL THEN
        RAISE EXCEPTION 'Directory no longer exists';
    END IF;
    IF old_path = '/home' THEN
        RAISE EXCEPTION 'The Home directory cannot be moved or renamed';
    END IF;
    IF p_new_path IS NULL OR p_new_path !~ '^/home/.+' THEN
        RAISE EXCEPTION 'Destination path must be inside /home';
    END IF;
    IF p_new_path = old_path THEN
        RETURN;
    END IF;
    IF left(p_new_path, length(old_path) + 1) = old_path || '/' THEN
        RAISE EXCEPTION 'A directory cannot be moved into its own subtree';
    END IF;

    parent_path := regexp_replace(p_new_path, '/[^/]+$', '');
    PERFORM id
    FROM public.directories
    WHERE username = p_username AND path = parent_path AND deleted_at IS NULL
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Destination parent directory does not exist';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM public.directories AS destination
        WHERE destination.username = p_username
          AND destination.deleted_at IS NULL
          AND (
              destination.path = p_new_path
              OR left(destination.path, length(p_new_path) + 1) = p_new_path || '/'
          )
          AND NOT (
              destination.path = old_path
              OR left(destination.path, length(old_path) + 1) = old_path || '/'
          )
    ) THEN
        RAISE EXCEPTION 'Destination directory path already exists';
    END IF;

    PERFORM set_config('storelimitless.skip_user_statistics', 'on', TRUE);

    UPDATE public.directories AS item
    SET path = p_new_path || substr(item.path, length(old_path) + 1),
        modified_at = now()
    WHERE item.username = p_username
      AND (
          item.path = old_path
          OR left(item.path, length(old_path) + 1) = old_path || '/'
      );

    PERFORM set_config('storelimitless.skip_user_statistics', 'off', TRUE);
    PERFORM public.storelimitless_refresh_user_statistics(p_username);
END;
$move_directory_tree$;

CREATE FUNCTION public.storelimitless_delete_directory_tree(
    p_username TEXT, p_directory_id BIGINT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $delete_directory_tree$
DECLARE
    root_path TEXT;
    subtree_ids BIGINT[];
BEGIN
    SELECT path INTO root_path
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username
    FOR UPDATE;

    IF root_path IS NULL THEN
        RETURN;
    END IF;
    IF root_path = '/home' THEN
        RAISE EXCEPTION 'The Home directory cannot be permanently deleted';
    END IF;

    SELECT array_agg(id) INTO subtree_ids
    FROM public.directories
    WHERE username = p_username
      AND (
          path = root_path
          OR left(path, length(root_path) + 1) = root_path || '/'
      );

    PERFORM set_config('storelimitless.skip_user_statistics', 'on', TRUE);

    DELETE FROM public.files
    WHERE username = p_username AND directory_id = ANY(subtree_ids);

    DELETE FROM public.directories
    WHERE username = p_username AND id = ANY(subtree_ids);

    PERFORM set_config('storelimitless.skip_user_statistics', 'off', TRUE);
    PERFORM public.storelimitless_refresh_user_statistics(p_username);
END;
$delete_directory_tree$;

-- Recompute the JSON counters once from authoritative rows, then remove old columns.
DO $refresh_all_user_statistics$
DECLARE
    account RECORD;
BEGIN
    FOR account IN SELECT username FROM public.users LOOP
        PERFORM public.storelimitless_refresh_user_statistics(account.username);
    END LOOP;
END;
$refresh_all_user_statistics$;

ALTER TABLE public.directories
    DROP COLUMN IF EXISTS directory_count,
    DROP COLUMN IF EXISTS file_count;

ALTER TABLE public.users
    DROP COLUMN IF EXISTS home_directory_count,
    DROP COLUMN IF EXISTS home_file_count,
    DROP COLUMN IF EXISTS favorite_file_count,
    DROP COLUMN IF EXISTS favorite_folder_count;

ALTER TABLE public.files
    DROP COLUMN IF EXISTS description;

COMMIT;
, '');
        UPDATE public.directories
        SET metadata = jsonb_set(
            COALESCE(metadata, '{"schema_version":2,"generation":0,"archives":[]}'::jsonb),
            '{status}', '"stale"'::jsonb, TRUE
        )
        WHERE username = OLD.username AND path = parent_path;
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$invalidate_directory_preview_metadata$;

DROP TRIGGER IF EXISTS trg_storelimitless_invalidate_file_preview_metadata ON public.files;
DROP TRIGGER IF EXISTS trg_storelimitless_invalidate_directory_preview_metadata ON public.directories;

CREATE TRIGGER trg_storelimitless_invalidate_file_preview_metadata
AFTER INSERT OR DELETE OR UPDATE OF directory_id, name, type, size, modified_at, deleted_at
ON public.files
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_invalidate_directory_preview_metadata();

CREATE TRIGGER trg_storelimitless_invalidate_directory_preview_metadata
AFTER INSERT OR DELETE OR UPDATE OF path, deleted_at
ON public.directories
FOR EACH ROW EXECUTE FUNCTION public.storelimitless_invalidate_directory_preview_metadata();

-- Keep subtree rename/move atomic, but no longer maintain denormalized counters.
CREATE FUNCTION public.storelimitless_move_directory_tree(
    p_username TEXT, p_directory_id BIGINT, p_new_path TEXT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $move_directory_tree$
DECLARE
    old_path TEXT;
    parent_path TEXT;
BEGIN
    SELECT path INTO old_path
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username AND deleted_at IS NULL
    FOR UPDATE;

    IF old_path IS NULL THEN
        RAISE EXCEPTION 'Directory no longer exists';
    END IF;
    IF old_path = '/home' THEN
        RAISE EXCEPTION 'The Home directory cannot be moved or renamed';
    END IF;
    IF p_new_path IS NULL OR p_new_path !~ '^/home/.+' THEN
        RAISE EXCEPTION 'Destination path must be inside /home';
    END IF;
    IF p_new_path = old_path THEN
        RETURN;
    END IF;
    IF left(p_new_path, length(old_path) + 1) = old_path || '/' THEN
        RAISE EXCEPTION 'A directory cannot be moved into its own subtree';
    END IF;

    parent_path := regexp_replace(p_new_path, '/[^/]+$', '');
    PERFORM id
    FROM public.directories
    WHERE username = p_username AND path = parent_path AND deleted_at IS NULL
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Destination parent directory does not exist';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM public.directories AS destination
        WHERE destination.username = p_username
          AND destination.deleted_at IS NULL
          AND (
              destination.path = p_new_path
              OR left(destination.path, length(p_new_path) + 1) = p_new_path || '/'
          )
          AND NOT (
              destination.path = old_path
              OR left(destination.path, length(old_path) + 1) = old_path || '/'
          )
    ) THEN
        RAISE EXCEPTION 'Destination directory path already exists';
    END IF;

    PERFORM set_config('storelimitless.skip_user_statistics', 'on', TRUE);

    UPDATE public.directories AS item
    SET path = p_new_path || substr(item.path, length(old_path) + 1),
        modified_at = now()
    WHERE item.username = p_username
      AND (
          item.path = old_path
          OR left(item.path, length(old_path) + 1) = old_path || '/'
      );

    PERFORM set_config('storelimitless.skip_user_statistics', 'off', TRUE);
    PERFORM public.storelimitless_refresh_user_statistics(p_username);
END;
$move_directory_tree$;

CREATE FUNCTION public.storelimitless_delete_directory_tree(
    p_username TEXT, p_directory_id BIGINT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $delete_directory_tree$
DECLARE
    root_path TEXT;
    subtree_ids BIGINT[];
BEGIN
    SELECT path INTO root_path
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username
    FOR UPDATE;

    IF root_path IS NULL THEN
        RETURN;
    END IF;
    IF root_path = '/home' THEN
        RAISE EXCEPTION 'The Home directory cannot be permanently deleted';
    END IF;

    SELECT array_agg(id) INTO subtree_ids
    FROM public.directories
    WHERE username = p_username
      AND (
          path = root_path
          OR left(path, length(root_path) + 1) = root_path || '/'
      );

    PERFORM set_config('storelimitless.skip_user_statistics', 'on', TRUE);

    DELETE FROM public.files
    WHERE username = p_username AND directory_id = ANY(subtree_ids);

    DELETE FROM public.directories
    WHERE username = p_username AND id = ANY(subtree_ids);

    PERFORM set_config('storelimitless.skip_user_statistics', 'off', TRUE);
    PERFORM public.storelimitless_refresh_user_statistics(p_username);
END;
$delete_directory_tree$;

-- Recompute the JSON counters once from authoritative rows, then remove old columns.
DO $refresh_all_user_statistics$
DECLARE
    account RECORD;
BEGIN
    FOR account IN SELECT username FROM public.users LOOP
        PERFORM public.storelimitless_refresh_user_statistics(account.username);
    END LOOP;
END;
$refresh_all_user_statistics$;

ALTER TABLE public.directories
    DROP COLUMN IF EXISTS directory_count,
    DROP COLUMN IF EXISTS file_count;

ALTER TABLE public.users
    DROP COLUMN IF EXISTS home_directory_count,
    DROP COLUMN IF EXISTS home_file_count,
    DROP COLUMN IF EXISTS favorite_file_count,
    DROP COLUMN IF EXISTS favorite_folder_count;

ALTER TABLE public.files
    DROP COLUMN IF EXISTS description;

COMMIT;
