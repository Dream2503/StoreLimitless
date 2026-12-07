-- Phase Five: transactional, immediate directory/file counters and upload idempotency.
ALTER TABLE public.files ADD COLUMN IF NOT EXISTS upload_job_id TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS uq_files_upload_job_id
    ON public.files (upload_job_id) WHERE upload_job_id IS NOT NULL;

CREATE OR REPLACE FUNCTION public.storelimitless_maintain_directory_parent_count()
RETURNS TRIGGER LANGUAGE plpgsql SET search_path = pg_catalog, public
AS $function$
DECLARE old_parent TEXT; new_parent TEXT;
BEGIN
    IF current_setting('storelimitless.skip_directory_parent_count', true) = 'on' THEN RETURN NULL; END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.deleted_at IS NULL THEN
            new_parent := regexp_replace(NEW.path, '/[^/]+$', '');
            UPDATE public.directories SET directory_count = directory_count + 1
            WHERE username = NEW.username AND path = new_parent;
        END IF;
        RETURN NULL;
    ELSIF TG_OP = 'DELETE' THEN
        IF OLD.deleted_at IS NULL THEN
            old_parent := regexp_replace(OLD.path, '/[^/]+$', '');
            UPDATE public.directories SET directory_count = directory_count - 1
            WHERE username = OLD.username AND path = old_parent;
        END IF;
        RETURN NULL;
    END IF;
    old_parent := regexp_replace(OLD.path, '/[^/]+$', '');
    new_parent := regexp_replace(NEW.path, '/[^/]+$', '');
    IF OLD.deleted_at IS NULL AND (
        NEW.deleted_at IS NOT NULL OR OLD.username IS DISTINCT FROM NEW.username
        OR old_parent IS DISTINCT FROM new_parent
    ) THEN
        UPDATE public.directories SET directory_count = directory_count - 1
        WHERE username = OLD.username AND path = old_parent;
    END IF;
    IF NEW.deleted_at IS NULL AND (
        OLD.deleted_at IS NOT NULL OR OLD.username IS DISTINCT FROM NEW.username
        OR old_parent IS DISTINCT FROM new_parent
    ) THEN
        UPDATE public.directories SET directory_count = directory_count + 1
        WHERE username = NEW.username AND path = new_parent;
    END IF;
    RETURN NULL;
END;
$function$;

CREATE OR REPLACE FUNCTION public.storelimitless_maintain_directory_file_count()
RETURNS TRIGGER LANGUAGE plpgsql SET search_path = pg_catalog, public
AS $function$
DECLARE old_visible BOOLEAN; new_visible BOOLEAN;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.deleted_at IS NULL AND NEW.name NOT IN ('.clipboard.json', '.__folder__') THEN
            UPDATE public.directories SET file_count = file_count + 1 WHERE id = NEW.directory_id;
        END IF;
        RETURN NULL;
    ELSIF TG_OP = 'DELETE' THEN
        IF OLD.deleted_at IS NULL AND OLD.name NOT IN ('.clipboard.json', '.__folder__') THEN
            UPDATE public.directories SET file_count = file_count - 1 WHERE id = OLD.directory_id;
        END IF;
        RETURN NULL;
    END IF;
    old_visible := OLD.deleted_at IS NULL AND OLD.name NOT IN ('.clipboard.json', '.__folder__');
    new_visible := NEW.deleted_at IS NULL AND NEW.name NOT IN ('.clipboard.json', '.__folder__');
    IF old_visible AND (NOT new_visible OR OLD.directory_id IS DISTINCT FROM NEW.directory_id) THEN
        UPDATE public.directories SET file_count = file_count - 1 WHERE id = OLD.directory_id;
    END IF;
    IF new_visible AND (NOT old_visible OR OLD.directory_id IS DISTINCT FROM NEW.directory_id) THEN
        UPDATE public.directories SET file_count = file_count + 1 WHERE id = NEW.directory_id;
    END IF;
    RETURN NULL;
END;
$function$;

CREATE OR REPLACE FUNCTION public.storelimitless_sync_user_home_counts()
RETURNS TRIGGER LANGUAGE plpgsql SET search_path = pg_catalog, public
AS $function$
BEGIN
    IF NEW.path = '/home' THEN
        UPDATE public.users
        SET home_directory_count = NEW.directory_count, home_file_count = NEW.file_count
        WHERE username = NEW.username
          AND (home_directory_count IS DISTINCT FROM NEW.directory_count
               OR home_file_count IS DISTINCT FROM NEW.file_count);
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
AFTER INSERT OR UPDATE OF directory_count, file_count
ON public.directories FOR EACH ROW
EXECUTE FUNCTION public.storelimitless_sync_user_home_counts();

CREATE OR REPLACE FUNCTION public.storelimitless_move_directory_tree(
    p_username TEXT, p_directory_id BIGINT, p_new_path TEXT
)
RETURNS VOID LANGUAGE plpgsql SET search_path = pg_catalog, public
AS $function$
DECLARE
    old_path TEXT; source_parent TEXT; destination_parent TEXT;
    source_parent_id BIGINT; destination_parent_id BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(p_username, 730201));
    SELECT path INTO old_path FROM public.directories
    WHERE id = p_directory_id AND username = p_username AND deleted_at IS NULL;
    IF NOT FOUND THEN RAISE EXCEPTION 'Active directory not found'; END IF;
    IF old_path = '/home' THEN RAISE EXCEPTION 'Home cannot be moved or renamed'; END IF;
    IF p_new_path IS NULL OR p_new_path = '' OR left(p_new_path, 1) <> '/' THEN
        RAISE EXCEPTION 'Destination path must be absolute';
    END IF;
    IF p_new_path = old_path THEN RETURN; END IF;
    IF left(p_new_path, length(old_path) + 1) = old_path || '/' THEN
        RAISE EXCEPTION 'A directory cannot be moved into itself or a descendant';
    END IF;

    source_parent := regexp_replace(old_path, '/[^/]+$', '');
    destination_parent := regexp_replace(p_new_path, '/[^/]+$', '');
    PERFORM id FROM public.directories
    WHERE username = p_username
      AND (path = source_parent OR path = destination_parent
           OR path = old_path OR left(path, length(old_path) + 1) = old_path || '/')
    ORDER BY id FOR UPDATE;

    SELECT path INTO old_path FROM public.directories
    WHERE id = p_directory_id AND username = p_username AND deleted_at IS NULL
    FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Directory changed while being moved'; END IF;
    source_parent := regexp_replace(old_path, '/[^/]+$', '');
    destination_parent := regexp_replace(p_new_path, '/[^/]+$', '');

    SELECT id INTO source_parent_id FROM public.directories
    WHERE username = p_username AND path = source_parent AND deleted_at IS NULL;
    SELECT id INTO destination_parent_id FROM public.directories
    WHERE username = p_username AND path = destination_parent AND deleted_at IS NULL;
    IF source_parent_id IS NULL OR destination_parent_id IS NULL THEN
        RAISE EXCEPTION 'Source or destination parent directory is unavailable';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.directories
        WHERE username = p_username AND path = p_new_path AND id <> p_directory_id
    ) THEN
        RAISE EXCEPTION 'A directory already exists at the destination';
    END IF;

    PERFORM set_config('storelimitless.skip_directory_parent_count', 'on', true);
    UPDATE public.directories
    SET path = p_new_path || substring(path FROM length(old_path) + 1), modified_at = NOW()
    WHERE username = p_username
      AND (path = old_path OR left(path, length(old_path) + 1) = old_path || '/');
    PERFORM set_config('storelimitless.skip_directory_parent_count', 'off', true);

    IF source_parent_id <> destination_parent_id THEN
        UPDATE public.directories SET directory_count = directory_count - 1 WHERE id = source_parent_id;
        UPDATE public.directories SET directory_count = directory_count + 1 WHERE id = destination_parent_id;
    END IF;
END;
$function$;

CREATE OR REPLACE FUNCTION public.storelimitless_delete_directory_tree(
    p_username TEXT, p_directory_id BIGINT
)
RETURNS VOID LANGUAGE plpgsql SET search_path = pg_catalog, public
AS $function$
DECLARE root_path TEXT; root_deleted_at TIMESTAMPTZ; parent_path TEXT;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(p_username, 730201));
    -- Read the path without taking a row lock, then acquire the parent and
    -- subtree rows together in stable ID order to match all other mutations.
    SELECT path INTO root_path
    FROM public.directories WHERE id = p_directory_id AND username = p_username;
    IF NOT FOUND THEN RETURN; END IF;
    parent_path := regexp_replace(root_path, '/[^/]+
    WHERE d.username = p_username
      AND (d.path = root_path OR left(d.path, length(root_path) + 1) = root_path || '/')
      AND f.directory_id = d.id;

    DELETE FROM public.directories
    WHERE username = p_username
      AND (path = root_path OR left(path, length(root_path) + 1) = root_path || '/');
END;
$function$;

CREATE OR REPLACE FUNCTION public.storelimitless_reconcile_directory_counts()
RETURNS JSONB LANGUAGE plpgsql SET search_path = pg_catalog, public
AS $function$
DECLARE directories_updated BIGINT; users_updated BIGINT;
BEGIN
    LOCK TABLE public.directories, public.files IN SHARE ROW EXCLUSIVE MODE;

    INSERT INTO public.directories (path, modified_at, deleted_at, username)
    SELECT '/home', NOW(), NULL, u.username FROM public.users AS u
    WHERE NOT EXISTS (
        SELECT 1 FROM public.directories AS h
        WHERE h.username = u.username AND h.path = '/home'
    )
    ON CONFLICT (path, username) DO NOTHING;

    WITH expected AS (
        SELECT p.id,
            (SELECT COUNT(*)::INTEGER FROM public.directories AS c
             WHERE c.username = p.username AND c.deleted_at IS NULL
               AND regexp_replace(c.path, '/[^/]+$', '') = p.path) AS directory_count,
            (SELECT COUNT(*)::INTEGER FROM public.files AS f
             WHERE f.directory_id = p.id AND f.deleted_at IS NULL
               AND f.name NOT IN ('.clipboard.json', '.__folder__')) AS file_count
        FROM public.directories AS p
    )
    UPDATE public.directories AS d
    SET directory_count = e.directory_count, file_count = e.file_count
    FROM expected AS e
    WHERE d.id = e.id
      AND (d.directory_count IS DISTINCT FROM e.directory_count
           OR d.file_count IS DISTINCT FROM e.file_count);
    GET DIAGNOSTICS directories_updated = ROW_COUNT;

    UPDATE public.users AS u
    SET home_directory_count = h.directory_count, home_file_count = h.file_count
    FROM public.directories AS h
    WHERE h.username = u.username AND h.path = '/home'
      AND (u.home_directory_count IS DISTINCT FROM h.directory_count
           OR u.home_file_count IS DISTINCT FROM h.file_count);
    GET DIAGNOSTICS users_updated = ROW_COUNT;

    RETURN jsonb_build_object(
        'directories_updated', directories_updated,
        'users_updated', users_updated,
        'verified',
        NOT EXISTS (
            SELECT 1 FROM public.directories AS d
            WHERE d.directory_count <> (
                SELECT COUNT(*)::INTEGER FROM public.directories AS c
                WHERE c.username = d.username AND c.deleted_at IS NULL
                  AND regexp_replace(c.path, '/[^/]+$', '') = d.path
            )
            OR d.file_count <> (
                SELECT COUNT(*)::INTEGER FROM public.files AS f
                WHERE f.directory_id = d.id AND f.deleted_at IS NULL
                  AND f.name NOT IN ('.clipboard.json', '.__folder__')
            )
        )
        AND NOT EXISTS (
            SELECT 1 FROM public.users AS u
            LEFT JOIN public.directories AS h
              ON h.username = u.username AND h.path = '/home'
            WHERE h.id IS NULL
               OR u.home_directory_count IS DISTINCT FROM h.directory_count
               OR u.home_file_count IS DISTINCT FROM h.file_count
        )
    );
END;
$function$;

-- Normalize Phase Four backfill values and fail this migration if any counter is inconsistent.
DO $verify$
DECLARE result JSONB;
BEGIN
    result := public.storelimitless_reconcile_directory_counts();
    IF COALESCE((result ->> 'verified')::BOOLEAN, FALSE) IS NOT TRUE THEN
        RAISE EXCEPTION 'StoreLimitless transactional directory-count verification failed';
    END IF;
END;
$verify$;

COMMENT ON COLUMN public.files.upload_job_id IS
    'Upload-job idempotency key; retries reuse the already committed file row.';
, '');

    PERFORM id FROM public.directories
    WHERE username = p_username
      AND (path = parent_path OR path = root_path
           OR left(path, length(root_path) + 1) = root_path || '/')
    ORDER BY id FOR UPDATE;

    SELECT path, deleted_at INTO root_path, root_deleted_at
    FROM public.directories WHERE id = p_directory_id AND username = p_username FOR UPDATE;
    IF NOT FOUND THEN RETURN; END IF;
    IF root_path = '/home' THEN RAISE EXCEPTION 'Home cannot be permanently deleted'; END IF;
    IF root_deleted_at IS NULL THEN RAISE EXCEPTION 'Directory must be in trash before permanent deletion'; END IF;

    DELETE FROM public.files AS f USING public.directories AS d
    WHERE d.username = p_username
      AND (d.path = root_path OR left(d.path, length(root_path) + 1) = root_path || '/')
      AND f.directory_id = d.id;

    DELETE FROM public.directories
    WHERE username = p_username
      AND (path = root_path OR left(path, length(root_path) + 1) = root_path || '/');
END;
$function$;

CREATE OR REPLACE FUNCTION public.storelimitless_reconcile_directory_counts()
RETURNS JSONB LANGUAGE plpgsql SET search_path = pg_catalog, public
AS $function$
DECLARE directories_updated BIGINT; users_updated BIGINT;
BEGIN
    LOCK TABLE public.directories, public.files IN SHARE ROW EXCLUSIVE MODE;

    INSERT INTO public.directories (path, modified_at, deleted_at, username)
    SELECT '/home', NOW(), NULL, u.username FROM public.users AS u
    WHERE NOT EXISTS (
        SELECT 1 FROM public.directories AS h
        WHERE h.username = u.username AND h.path = '/home'
    )
    ON CONFLICT (path, username) DO NOTHING;

    WITH expected AS (
        SELECT p.id,
            (SELECT COUNT(*)::INTEGER FROM public.directories AS c
             WHERE c.username = p.username AND c.deleted_at IS NULL
               AND regexp_replace(c.path, '/[^/]+$', '') = p.path) AS directory_count,
            (SELECT COUNT(*)::INTEGER FROM public.files AS f
             WHERE f.directory_id = p.id AND f.deleted_at IS NULL
               AND f.name NOT IN ('.clipboard.json', '.__folder__')) AS file_count
        FROM public.directories AS p
    )
    UPDATE public.directories AS d
    SET directory_count = e.directory_count, file_count = e.file_count
    FROM expected AS e
    WHERE d.id = e.id
      AND (d.directory_count IS DISTINCT FROM e.directory_count
           OR d.file_count IS DISTINCT FROM e.file_count);
    GET DIAGNOSTICS directories_updated = ROW_COUNT;

    UPDATE public.users AS u
    SET home_directory_count = h.directory_count, home_file_count = h.file_count
    FROM public.directories AS h
    WHERE h.username = u.username AND h.path = '/home'
      AND (u.home_directory_count IS DISTINCT FROM h.directory_count
           OR u.home_file_count IS DISTINCT FROM h.file_count);
    GET DIAGNOSTICS users_updated = ROW_COUNT;

    RETURN jsonb_build_object(
        'directories_updated', directories_updated,
        'users_updated', users_updated,
        'verified',
        NOT EXISTS (
            SELECT 1 FROM public.directories AS d
            WHERE d.directory_count <> (
                SELECT COUNT(*)::INTEGER FROM public.directories AS c
                WHERE c.username = d.username AND c.deleted_at IS NULL
                  AND regexp_replace(c.path, '/[^/]+$', '') = d.path
            )
            OR d.file_count <> (
                SELECT COUNT(*)::INTEGER FROM public.files AS f
                WHERE f.directory_id = d.id AND f.deleted_at IS NULL
                  AND f.name NOT IN ('.clipboard.json', '.__folder__')
            )
        )
        AND NOT EXISTS (
            SELECT 1 FROM public.users AS u
            LEFT JOIN public.directories AS h
              ON h.username = u.username AND h.path = '/home'
            WHERE h.id IS NULL
               OR u.home_directory_count IS DISTINCT FROM h.directory_count
               OR u.home_file_count IS DISTINCT FROM h.file_count
        )
    );
END;
$function$;

-- Normalize Phase Four backfill values against the complete internal-file exclusion list.
SELECT public.storelimitless_reconcile_directory_counts();

COMMENT ON COLUMN public.files.upload_job_id IS
    'Upload-job idempotency key; retries reuse the already committed file row.';
