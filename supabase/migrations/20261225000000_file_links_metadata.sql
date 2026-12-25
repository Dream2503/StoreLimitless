-- Ensure each file_links row has an independent metadata text array.
-- Existing metadata values are retained; new rows start with an empty array.

SET lock_timeout = '5s';
SET statement_timeout = '30s';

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
