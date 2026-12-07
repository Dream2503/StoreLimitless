-- Phase Five: make directory counters transactional with every durable mutation.
-- All increments/decrements are SQL arithmetic updates inside the same transaction
-- as the corresponding file/directory row mutation.

ALTER TABLE public.files
    ADD COLUMN IF NOT EXISTS upload_job_id TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_files_upload_job_id
    ON public.files (upload_job_id)
    WHERE upload_job_id IS NOT NULL;

CREATE OR REPLACE FUNCTION public.storelimitless_maintain_directory_parent_count()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $function$
DECLARE
    old_parent_path TEXT;
    new_parent_path TEXT;
BEGIN
    -- The tree-move RPC updates an entire path prefix in one statement and
    -- adjusts only the moved root's external parents explicitly.
    IF current_setting('storelimitless.skip_directory_parent_count', true) = 'on' THEN
        RETURN NULL;
    END IF;

    IF TG_OP = 'INSERT' THEN
        IF NEW.deleted_at IS NULL THEN
            new_parent_path := regexp_replace(NEW.path, '/[^/]+$', '');
            UPDATE public.directories
            SET directory_count = directory_count + 1
            WHERE username = NEW.username AND path = new_parent_path;
        END IF;
        RETURN NULL;
    ELSIF TG_OP = 'DELETE' THEN
        IF OLD.deleted_at IS NULL THEN
            old_parent_path := regexp_replace(OLD.path, '/[^/]+$', '');
            UPDATE public.directories
            SET directory_count = directory_count - 1
            WHERE username = OLD.username AND path = old_parent_path;
        END IF;
        RETURN NULL;
    END IF;

    old_parent_path := regexp_replace(OLD.path, '/[^/]+$', '');
    new_parent_path := regexp_replace(NEW.path, '/[^/]+$', '');

    IF OLD.deleted_at IS NULL AND (
        NEW.deleted_at IS NOT NULL
        OR OLD.username IS DISTINCT FROM NEW.username
        OR old_parent_path IS DISTINCT FROM new_parent_path
    ) THEN
        UPDATE public.directories
        SET directory_count = directory_count - 1
        WHERE username = OLD.username AND path = old_parent_path;
    END IF;

    IF NEW.deleted_at IS NULL AND (
        OLD.deleted_at IS NOT NULL
        OR OLD.username IS DISTINCT FROM NEW.username
        OR old_parent_path IS DISTINCT FROM new_parent_path
    ) THEN
        UPDATE public.directories
        SET directory_count = directory_count + 1
        WHERE username = NEW.username AND path = new_parent_path;
    END IF;

    RETURN NULL;
END;
$function$;

CREATE OR REPLACE FUNCTION public.storelimitless_maintain_directory_file_count()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $function$
DECLARE
    old_visible BOOLEAN;
    new_visible BOOLEAN;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.deleted_at IS NULL AND NEW.name <> '.clipboard.json' THEN
            UPDATE public.directories
            SET file_count = file_count + 1
            WHERE id = NEW.directory_id;
        END IF;
        RETURN NULL;
    ELSIF TG_OP = 'DELETE' THEN
        IF OLD.deleted_at IS NULL AND OLD.name <> '.clipboard.json' THEN
            UPDATE public.directories
            SET file_count = file_count - 1
            WHERE id = OLD.directory_id;
        END IF;
        RETURN NULL;
    END IF;

    old_visible := OLD.deleted_at IS NULL AND OLD.name <> '.clipboard.json';
    new_visible := NEW.deleted_at IS NULL AND NEW.name <> '.clipboard.json';

    IF old_visible AND (
        NOT new_visible OR OLD.directory_id IS DISTINCT FROM NEW.directory_id
    ) THEN
        UPDATE public.directories
        SET file_count = file_count - 1
        WHERE id = OLD.directory_id;
    END IF;

    IF new_visible AND (
        NOT old_visible OR OLD.directory_id IS DISTINCT FROM NEW.directory_id
    ) THEN
        UPDATE public.directories
        SET file_count = file_count + 1
        WHERE id = NEW.directory_id;
    END IF;

    RETURN NULL;
END;
$function$;

CREATE OR REPLACE FUNCTION public.storelimitless_sync_user_home_counts()
RETURNS TRIGGER
LANGUAGE plpgsql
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

-- Rename/move an entire folder tree in one transaction. Internal descendants
-- retain their own child counts; only the moved root changes external parents.
CREATE OR REPLACE FUNCTION public.storelimitless_move_directory_tree(
    p_username TEXT,
    p_directory_id BIGINT,
    p_new_path TEXT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_old_path TEXT;
    v_source_parent_path TEXT;
    v_destination_parent_path TEXT;
    v_source_parent_id BIGINT;
    v_destination_parent_id BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(p_username, 730201));

    SELECT path INTO v_old_path
    FROM public.directories
    WHERE id = p_directory_id
      AND username = p_username
      AND deleted_at IS NULL;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Active directory not found';
    END IF;

    IF v_old_path = '/home' THEN
        RAISE EXCEPTION 'Home cannot be moved or renamed';
    END IF;

    IF p_new_path IS NULL OR p_new_path = '' OR left(p_new_path, 1) <> '/' THEN
        RAISE EXCEPTION 'Destination path must be absolute';
    END IF;

    IF p_new_path = v_old_path THEN
        RETURN;
    END IF;

    IF left(p_new_path, length(v_old_path) + 1) = v_old_path || '/' THEN
        RAISE EXCEPTION 'A directory cannot be moved into itself or a descendant';
    END IF;

    v_source_parent_path := regexp_replace(v_old_path, '/[^/]+$', '');
    v_destination_parent_path := regexp_replace(p_new_path, '/[^/]+$', '');

    -- Lock the root, both external parents, and every descendant in stable ID
    -- order. Uploads/folder creation lock their destination directory rows too.
    PERFORM id
    FROM public.directories
    WHERE username = p_username
      AND (
          path = v_source_parent_path
          OR path = v_destination_parent_path
          OR path = v_old_path
          OR left(path, length(v_old_path) + 1) = v_old_path || '/'
      )
    ORDER BY id
    FOR UPDATE;

    SELECT path INTO v_old_path
    FROM public.directories
    WHERE id = p_directory_id
      AND username = p_username
      AND deleted_at IS NULL
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Directory changed while being moved';
    END IF;

    v_source_parent_path := regexp_replace(v_old_path, '/[^/]+$', '');
    v_destination_parent_path := regexp_replace(p_new_path, '/[^/]+$', '');

    SELECT id INTO v_source_parent_id
    FROM public.directories
    WHERE username = p_username
      AND path = v_source_parent_path
      AND deleted_at IS NULL;

    SELECT id INTO v_destination_parent_id
    FROM public.directories
    WHERE username = p_username
      AND path = v_destination_parent_path
      AND deleted_at IS NULL;

    IF v_source_parent_id IS NULL OR v_destination_parent_id IS NULL THEN
        RAISE EXCEPTION 'Source or destination parent directory is unavailable';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM public.directories
        WHERE username = p_username
          AND path = p_new_path
          AND id <> p_directory_id
          AND NOT (left(path, length(v_old_path) + 1) = v_old_path || '/')
    ) THEN
        RAISE EXCEPTION 'A directory already exists at the destination';
    END IF;

    PERFORM set_config('storelimitless.skip_directory_parent_count', 'on', true);

    UPDATE public.directories
    SET path = p_new_path || substring(path FROM length(v_old_path) + 1),
        modified_at = NOW()
    WHERE username = p_username
      AND (
          path = v_old_path
          OR left(path, length(v_old_path) + 1) = v_old_path || '/'
      );

    PERFORM set_config('storelimitless.skip_directory_parent_count', 'off', true);

    IF v_source_parent_id <> v_destination_parent_id THEN
        UPDATE public.directories
        SET directory_count = directory_count - 1
        WHERE id = v_source_parent_id;

        UPDATE public.directories
        SET directory_count = directory_count + 1
        WHERE id = v_destination_parent_id;
    END IF;
END;
$function$;

-- Permanently delete a trashed directory and its complete subtree atomically.
-- Row triggers adjust each affected parent in the same transaction.
CREATE OR REPLACE FUNCTION public.storelimitless_delete_directory_tree(
    p_username TEXT,
    p_directory_id BIGINT
)
RETURNS VOID
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_root_path TEXT;
    v_root_deleted_at TIMESTAMPTZ;
    v_parent_path TEXT;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(p_username, 730201));

    SELECT path, deleted_at
    INTO v_root_path, v_root_deleted_at
    FROM public.directories
    WHERE id = p_directory_id AND username = p_username
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN;
    END IF;

    IF v_root_path = '/home' THEN
        RAISE EXCEPTION 'Home cannot be permanently deleted';
    END IF;

    IF v_root_deleted_at IS NULL THEN
        RAISE EXCEPTION 'Directory must be in trash before permanent deletion';
    END IF;

    v_parent_path := regexp_replace(v_root_path, '/[^/]+$', '');

    PERFORM id
    FROM public.directories
    WHERE username = p_username
      AND (
          path = v_parent_path
          OR path = v_root_path
          OR left(path, length(v_root_path) + 1) = v_root_path || '/'
      )
    ORDER BY id
    FOR UPDATE;

    DELETE FROM public.files AS f
    USING public.directories AS d
    WHERE d.username = p_username
      AND (
          d.path = v_root_path
          OR left(d.path, length(v_root_path) + 1) = v_root_path || '/'
      )
      AND f.directory_id = d.id;

    DELETE FROM public.directories
    WHERE username = p_username
      AND (
          path = v_root_path
          OR left(path, length(v_root_path) + 1) = v_root_path || '/'
      );
END;
$function$;

-- Reconciliation blocks concurrent file/directory writes while it rebuilds
-- every immediate count, then synchronizes the denormalized Home counters.
CREATE OR REPLACE FUNCTION public.storelimitless_reconcile_directory_counts()
RETURNS JSONB
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_directories_updated BIGINT;
    v_users_updated BIGINT;
BEGIN
    LOCK TABLE public.directories, public.files IN SHARE ROW EXCLUSIVE MODE;

    INSERT INTO public.directories (path, modified_at, deleted_at, username)
    SELECT '/home', NOW(), NULL, u.username
    FROM public.users AS u
    WHERE NOT EXISTS (
        SELECT 1
        FROM public.directories AS home
        WHERE home.username = u.username AND home.path = '/home'
    )
    ON CONFLICT (path, username) DO NOTHING;

    WITH expected AS (
        SELECT
            parent.id,
            (
                SELECT COUNT(*)::INTEGER
                FROM public.directories AS child
                WHERE child.username = parent.username
                  AND child.deleted_at IS NULL
                  AND regexp_replace(child.path, '/[^/]+$', '') = parent.path
            ) AS directory_count,
            (
                SELECT COUNT(*)::INTEGER
                FROM public.files AS f
                WHERE f.directory_id = parent.id
                  AND f.deleted_at IS NULL
                  AND f.name <> '.clipboard.json'
            ) AS file_count
        FROM public.directories AS parent
    )
    UPDATE public.directories AS d
    SET directory_count = expected.directory_count,
        file_count = expected.file_count
    FROM expected
    WHERE d.id = expected.id
      AND (
          d.directory_count IS DISTINCT FROM expected.directory_count
          OR d.file_count IS DISTINCT FROM expected.file_count
      );

    GET DIAGNOSTICS v_directories_updated = ROW_COUNT;

    UPDATE public.users AS u
    SET home_directory_count = h.directory_count,
        home_file_count = h.file_count
    FROM public.directories AS h
    WHERE h.username = u.username
      AND h.path = '/home'
      AND (
          u.home_directory_count IS DISTINCT FROM h.directory_count
          OR u.home_file_count IS DISTINCT FROM h.file_count
      );

    GET DIAGNOSTICS v_users_updated = ROW_COUNT;

    RETURN jsonb_build_object(
        'directories_updated', v_directories_updated,
        'users_updated', v_users_updated,
        'verified', (
            NOT EXISTS (
                SELECT 1
                FROM public.directories AS d
                WHERE d.directory_count <> (
                    SELECT COUNT(*)::INTEGER
                    FROM public.directories AS child
                    WHERE child.username = d.username
                      AND child.deleted_at IS NULL
                      AND regexp_replace(child.path, '/[^/]+
END;
$function$;

COMMENT ON COLUMN public.files.upload_job_id IS
    'Optional upload-job idempotency key. A retry for the same job reuses its committed file row.';
, '') = d.path
                )
                OR d.file_count <> (
                    SELECT COUNT(*)::INTEGER
                    FROM public.files AS f
                    WHERE f.directory_id = d.id
                      AND f.deleted_at IS NULL
                      AND f.name <> '.clipboard.json'
                )
            )
            AND NOT EXISTS (
                SELECT 1
                FROM public.users AS u
                LEFT JOIN public.directories AS home
                  ON home.username = u.username AND home.path = '/home'
                WHERE home.id IS NULL
                   OR u.home_directory_count IS DISTINCT FROM home.directory_count
                   OR u.home_file_count IS DISTINCT FROM home.file_count
            )
        )
    );
END;
$function$;

COMMENT ON COLUMN public.files.upload_job_id IS
    'Optional upload-job idempotency key. A retry for the same job reuses its committed file row.';
