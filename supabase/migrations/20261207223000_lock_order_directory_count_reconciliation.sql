-- Keep reconciliation lock acquisition in the same table order as file DML.
-- File mutations acquire a ROW EXCLUSIVE lock on files before their trigger updates directories.
-- Taking directories first here could deadlock with an in-flight file mutation.
CREATE OR REPLACE FUNCTION public.storelimitless_reconcile_directory_counts()
RETURNS JSONB
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $function$
DECLARE
    directories_updated BIGINT;
    users_updated BIGINT;
BEGIN
    LOCK TABLE public.files, public.directories IN SHARE ROW EXCLUSIVE MODE;

    INSERT INTO public.directories (path, modified_at, deleted_at, username)
    SELECT '/home', NOW(), NULL, u.username
    FROM public.users AS u
    WHERE NOT EXISTS (
        SELECT 1
        FROM public.directories AS h
        WHERE h.username = u.username AND h.path = '/home'
    )
    ON CONFLICT (path, username) DO NOTHING;

    WITH expected AS (
        SELECT
            p.id,
            (
                SELECT COUNT(*)::INTEGER
                FROM public.directories AS c
                WHERE c.username = p.username
                  AND c.deleted_at IS NULL
                  AND regexp_replace(c.path, '/[^/]+$', '') = p.path
            ) AS directory_count,
            (
                SELECT COUNT(*)::INTEGER
                FROM public.files AS f
                WHERE f.directory_id = p.id
                  AND f.deleted_at IS NULL
                  AND f.name NOT IN ('.clipboard.json', '.__folder__')
            ) AS file_count
        FROM public.directories AS p
    )
    UPDATE public.directories AS d
    SET directory_count = e.directory_count,
        file_count = e.file_count
    FROM expected AS e
    WHERE d.id = e.id
      AND (
          d.directory_count IS DISTINCT FROM e.directory_count
          OR d.file_count IS DISTINCT FROM e.file_count
      );
    GET DIAGNOSTICS directories_updated = ROW_COUNT;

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
    GET DIAGNOSTICS users_updated = ROW_COUNT;

    RETURN jsonb_build_object(
        'directories_updated', directories_updated,
        'users_updated', users_updated,
        'verified',
        NOT EXISTS (
            SELECT 1
            FROM public.directories AS d
            WHERE d.directory_count <> (
                SELECT COUNT(*)::INTEGER
                FROM public.directories AS c
                WHERE c.username = d.username
                  AND c.deleted_at IS NULL
                  AND regexp_replace(c.path, '/[^/]+$', '') = d.path
            )
            OR d.file_count <> (
                SELECT COUNT(*)::INTEGER
                FROM public.files AS f
                WHERE f.directory_id = d.id
                  AND f.deleted_at IS NULL
                  AND f.name NOT IN ('.clipboard.json', '.__folder__')
            )
        )
        AND NOT EXISTS (
            SELECT 1
            FROM public.users AS u
            LEFT JOIN public.directories AS h
              ON h.username = u.username AND h.path = '/home'
            WHERE h.id IS NULL
               OR u.home_directory_count IS DISTINCT FROM h.directory_count
               OR u.home_file_count IS DISTINCT FROM h.file_count
        )
    );
END;
$function$;
