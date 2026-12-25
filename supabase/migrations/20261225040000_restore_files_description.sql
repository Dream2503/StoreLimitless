-- Restore structured file descriptions after the preview cleanup migration.
-- This is additive and safe for databases where the column is already present.
SET lock_timeout = '5s';
SET statement_timeout = '30s';

ALTER TABLE public.files
    ADD COLUMN IF NOT EXISTS description JSONB;

DO $description_constraint$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_constraint
        WHERE conrelid = 'public.files'::regclass
          AND conname = 'ck_files_description_object'
          AND contype = 'c'
    ) THEN
        ALTER TABLE public.files
            ADD CONSTRAINT ck_files_description_object
            CHECK (description IS NULL OR jsonb_typeof(description) = 'object') NOT VALID;
    END IF;
END;
$description_constraint$;

ALTER TABLE public.files
    VALIDATE CONSTRAINT ck_files_description_object;

COMMENT ON COLUMN public.files.description IS
    'Structured file description metadata JSON object. This is separate from directory preview metadata.';
