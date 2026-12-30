-- Consolidate account-level counters and add per-directory archive pointers.
-- The legacy directory count columns remain for this rollout because existing
-- PostgreSQL triggers/functions still own their transactional maintenance.
BEGIN;

ALTER TABLE public.users
    ADD COLUMN IF NOT EXISTS statistics JSONB NOT NULL DEFAULT
    '{"home":{"directory_count":0,"file_count":0},"favorites":{"file_count":0,"directory_count":0}}'::jsonb;

UPDATE public.users AS u
SET statistics =
    jsonb_build_object(
        'home',
        jsonb_build_object(
            'directory_count', COALESCE((to_jsonb(u)->>'home_directory_count')::bigint, 0),
            'file_count', COALESCE((to_jsonb(u)->>'home_file_count')::bigint, 0)
        ),
        'favorites',
        jsonb_build_object(
            'file_count', COALESCE((to_jsonb(u)->>'favorite_file_count')::bigint, 0),
            'directory_count', COALESCE((to_jsonb(u)->>'favorite_folder_count')::bigint, 0)
        )
    )
WHERE u.statistics = '{"home":{"directory_count":0,"file_count":0},"favorites":{"file_count":0,"directory_count":0}}'::jsonb
   OR u.statistics IS NULL;

ALTER TABLE public.directories
    ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT
    '{"schema_version":1,"status":"empty","generation":0,"archives":[]}'::jsonb;

ALTER TABLE public.directories
    DROP CONSTRAINT IF EXISTS ck_directories_metadata_object;
ALTER TABLE public.directories
    ADD CONSTRAINT ck_directories_metadata_object
    CHECK (jsonb_typeof(metadata) = 'object') NOT VALID;

ALTER TABLE public.directories
    VALIDATE CONSTRAINT ck_directories_metadata_object;

ALTER TABLE public.users
    DROP CONSTRAINT IF EXISTS ck_users_statistics_object;
ALTER TABLE public.users
    ADD CONSTRAINT ck_users_statistics_object
    CHECK (
        jsonb_typeof(statistics) = 'object'
        AND jsonb_typeof(statistics->'home') = 'object'
        AND jsonb_typeof(statistics->'favorites') = 'object'
    ) NOT VALID;

ALTER TABLE public.users
    VALIDATE CONSTRAINT ck_users_statistics_object;

COMMIT;
