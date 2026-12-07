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
          AND regexp_replace(c.path, '/[^/]+$', '') = p.path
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
            new_parent_path := regexp_replace(NEW.path, '/[^/]+$', '');
            PERFORM public.storelimitless_adjust_parent_directory_count(NEW.username, new_parent_path, 1);
        END IF;
        RETURN NULL;
    ELSIF TG_OP = 'DELETE' THEN
        IF OLD.deleted_at IS NULL THEN
            old_parent_path := regexp_replace(OLD.path, '/[^/]+$', '');
            PERFORM public.storelimitless_adjust_parent_directory_count(OLD.username, old_parent_path, -1);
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
AFTER INSERT OR UPDATE OF directory_count, file_count ON public.directories
FOR EACH ROW
EXECUTE FUNCTION public.storelimitless_sync_user_home_counts();

DO $verify$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM public.directories AS child
        WHERE child.deleted_at IS NULL
          AND child.path <> '/home'
          AND NOT EXISTS (
              SELECT 1
              FROM public.directories AS parent
              WHERE parent.username = child.username
                AND parent.path = regexp_replace(child.path, '/[^/]+
        SELECT 1 FROM public.directories AS p
        WHERE p.directory_count <> (
            SELECT COUNT(*)::INTEGER FROM public.directories AS c
            WHERE c.username = p.username AND c.deleted_at IS NULL
              AND regexp_replace(c.path, '/[^/]+$', '') = p.path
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
    'Active immediate visible files; excludes descendants and the internal clipboard file.', '')
          )
    ) THEN
        RAISE WARNING 'StoreLimitless found active directories with no matching parent record; their own counts are still backfilled and no parent paths are invented';
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.directories AS p
        WHERE p.directory_count <> (
            SELECT COUNT(*)::INTEGER FROM public.directories AS c
            WHERE c.username = p.username AND c.deleted_at IS NULL
              AND regexp_replace(c.path, '/[^/]+$', '') = p.path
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