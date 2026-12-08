-- Maintain account-wide favorite counters transactionally for login skeleton previews.
ALTER TABLE public.users
    ADD COLUMN IF NOT EXISTS favorite_file_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS favorite_folder_count INTEGER NOT NULL DEFAULT 0;

-- Backfill existing accounts from active, user-visible favorites.
UPDATE public.users AS u
SET favorite_file_count = (
        SELECT COUNT(*)::INTEGER
        FROM public.files AS f
        WHERE f.username = u.username
          AND f.deleted_at IS NULL
          AND f.name NOT IN ('.clipboard.json', '.__folder__')
          AND COALESCE(f.tags @> '["favorite"]'::jsonb, FALSE)
    ),
    favorite_folder_count = (
        SELECT COUNT(*)::INTEGER
        FROM public.directories AS d
        WHERE d.username = u.username
          AND d.deleted_at IS NULL
          AND d.path <> '/home'
          AND COALESCE(d.tags @> '["favorite"]'::jsonb, FALSE)
    );

CREATE OR REPLACE FUNCTION public.storelimitless_adjust_user_favorite_counts(
    p_username TEXT,
    p_file_delta INTEGER DEFAULT 0,
    p_folder_delta INTEGER DEFAULT 0
)
RETURNS VOID
LANGUAGE SQL
SET search_path = pg_catalog, public
AS $function$
    UPDATE public.users
    SET favorite_file_count = favorite_file_count + p_file_delta,
        favorite_folder_count = favorite_folder_count + p_folder_delta
    WHERE username = p_username;
$function$;

CREATE OR REPLACE FUNCTION public.storelimitless_maintain_file_favorite_count()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $function$
DECLARE
    old_favorite BOOLEAN;
    new_favorite BOOLEAN;
BEGIN
    IF TG_OP = 'INSERT' THEN
        new_favorite := NEW.deleted_at IS NULL
            AND NEW.name NOT IN ('.clipboard.json', '.__folder__')
            AND COALESCE(NEW.tags @> '["favorite"]'::jsonb, FALSE);
        IF new_favorite THEN
            PERFORM public.storelimitless_adjust_user_favorite_counts(NEW.username, 1, 0);
        END IF;
        RETURN NULL;
    ELSIF TG_OP = 'DELETE' THEN
        old_favorite := OLD.deleted_at IS NULL
            AND OLD.name NOT IN ('.clipboard.json', '.__folder__')
            AND COALESCE(OLD.tags @> '["favorite"]'::jsonb, FALSE);
        IF old_favorite THEN
            PERFORM public.storelimitless_adjust_user_favorite_counts(OLD.username, -1, 0);
        END IF;
        RETURN NULL;
    END IF;

    old_favorite := OLD.deleted_at IS NULL
        AND OLD.name NOT IN ('.clipboard.json', '.__folder__')
        AND COALESCE(OLD.tags @> '["favorite"]'::jsonb, FALSE);
    new_favorite := NEW.deleted_at IS NULL
        AND NEW.name NOT IN ('.clipboard.json', '.__folder__')
        AND COALESCE(NEW.tags @> '["favorite"]'::jsonb, FALSE);

    IF OLD.username IS DISTINCT FROM NEW.username THEN
        IF old_favorite THEN
            PERFORM public.storelimitless_adjust_user_favorite_counts(OLD.username, -1, 0);
        END IF;
        IF new_favorite THEN
            PERFORM public.storelimitless_adjust_user_favorite_counts(NEW.username, 1, 0);
        END IF;
    ELSIF old_favorite IS DISTINCT FROM new_favorite THEN
        PERFORM public.storelimitless_adjust_user_favorite_counts(
            NEW.username, CASE WHEN new_favorite THEN 1 ELSE -1 END, 0
        );
    END IF;
    RETURN NULL;
END;
$function$;

CREATE OR REPLACE FUNCTION public.storelimitless_maintain_directory_favorite_count()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $function$
DECLARE
    old_favorite BOOLEAN;
    new_favorite BOOLEAN;
BEGIN
    IF TG_OP = 'INSERT' THEN
        new_favorite := NEW.deleted_at IS NULL
            AND NEW.path <> '/home'
            AND COALESCE(NEW.tags @> '["favorite"]'::jsonb, FALSE);
        IF new_favorite THEN
            PERFORM public.storelimitless_adjust_user_favorite_counts(NEW.username, 0, 1);
        END IF;
        RETURN NULL;
    ELSIF TG_OP = 'DELETE' THEN
        old_favorite := OLD.deleted_at IS NULL
            AND OLD.path <> '/home'
            AND COALESCE(OLD.tags @> '["favorite"]'::jsonb, FALSE);
        IF old_favorite THEN
            PERFORM public.storelimitless_adjust_user_favorite_counts(OLD.username, 0, -1);
        END IF;
        RETURN NULL;
    END IF;

    old_favorite := OLD.deleted_at IS NULL
        AND OLD.path <> '/home'
        AND COALESCE(OLD.tags @> '["favorite"]'::jsonb, FALSE);
    new_favorite := NEW.deleted_at IS NULL
        AND NEW.path <> '/home'
        AND COALESCE(NEW.tags @> '["favorite"]'::jsonb, FALSE);

    IF OLD.username IS DISTINCT FROM NEW.username THEN
        IF old_favorite THEN
            PERFORM public.storelimitless_adjust_user_favorite_counts(OLD.username, 0, -1);
        END IF;
        IF new_favorite THEN
            PERFORM public.storelimitless_adjust_user_favorite_counts(NEW.username, 0, 1);
        END IF;
    ELSIF old_favorite IS DISTINCT FROM new_favorite THEN
        PERFORM public.storelimitless_adjust_user_favorite_counts(
            NEW.username, 0, CASE WHEN new_favorite THEN 1 ELSE -1 END
        );
    END IF;
    RETURN NULL;
END;
$function$;

DROP TRIGGER IF EXISTS files_maintain_user_favorite_count ON public.files;
CREATE TRIGGER files_maintain_user_favorite_count
AFTER INSERT OR DELETE OR UPDATE OF username, name, tags, deleted_at
ON public.files
FOR EACH ROW
EXECUTE FUNCTION public.storelimitless_maintain_file_favorite_count();

DROP TRIGGER IF EXISTS directories_maintain_user_favorite_count ON public.directories;
CREATE TRIGGER directories_maintain_user_favorite_count
AFTER INSERT OR DELETE OR UPDATE OF username, path, tags, deleted_at
ON public.directories
FOR EACH ROW
EXECUTE FUNCTION public.storelimitless_maintain_directory_favorite_count();

DO $verify$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM public.users AS u
        WHERE u.favorite_file_count <> (
            SELECT COUNT(*)::INTEGER
            FROM public.files AS f
            WHERE f.username = u.username
              AND f.deleted_at IS NULL
              AND f.name NOT IN ('.clipboard.json', '.__folder__')
              AND COALESCE(f.tags @> '["favorite"]'::jsonb, FALSE)
        )
        OR u.favorite_folder_count <> (
            SELECT COUNT(*)::INTEGER
            FROM public.directories AS d
            WHERE d.username = u.username
              AND d.deleted_at IS NULL
              AND d.path <> '/home'
              AND COALESCE(d.tags @> '["favorite"]'::jsonb, FALSE)
        )
    ) THEN
        RAISE EXCEPTION 'StoreLimitless favorite counter backfill verification failed';
    END IF;
END;
$verify$;

COMMENT ON COLUMN public.users.favorite_file_count IS
    'Active, user-visible favorite files across the account; excludes internal marker files.';
COMMENT ON COLUMN public.users.favorite_folder_count IS
    'Active favorite directories across the account; excludes the Home root.';
