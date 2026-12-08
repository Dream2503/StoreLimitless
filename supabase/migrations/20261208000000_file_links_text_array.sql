-- Keep only ordered Discord channel/message references in public.file_links.
-- The first value in every legacy JSONB pair is retained; temporary attachment URLs
-- in the second value are intentionally discarded.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '120s';

DO $file_links_to_text_array$
DECLARE
    links_type TEXT;
BEGIN
    SELECT t.typname
    INTO links_type
    FROM pg_catalog.pg_attribute AS a
    JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
    WHERE a.attrelid = 'public.file_links'::regclass
      AND a.attname = 'links'
      AND a.attnum > 0
      AND NOT a.attisdropped;

    IF links_type = 'jsonb' THEN
        IF EXISTS (
            SELECT 1
            FROM public.file_links AS fl
            CROSS JOIN LATERAL jsonb_array_elements(fl.links) AS entry(value)
            WHERE CASE
                WHEN jsonb_typeof(entry.value) = 'array' THEN
                    jsonb_array_length(entry.value) <> 2
                    OR jsonb_typeof(entry.value -> 0) <> 'string'
                ELSE TRUE
            END
        ) THEN
            RAISE EXCEPTION
                'Cannot migrate public.file_links: found malformed message-reference pairs';
        END IF;

        ALTER TABLE public.file_links
            ADD COLUMN links_text TEXT[] NOT NULL DEFAULT ARRAY[]::text[];

        UPDATE public.file_links AS fl
        SET links_text = COALESCE(
            (
                SELECT array_agg(entry.value ->> 0 ORDER BY entry.ordinal)
                FROM jsonb_array_elements(fl.links) WITH ORDINALITY
                    AS entry(value, ordinal)
            ),
            ARRAY[]::text[]
        );

        ALTER TABLE public.file_links
            DROP CONSTRAINT IF EXISTS file_links_links_array_check;
        ALTER TABLE public.file_links DROP COLUMN links;
        ALTER TABLE public.file_links RENAME COLUMN links_text TO links;
    ELSIF links_type = '_varchar' THEN
        ALTER TABLE public.file_links
            DROP CONSTRAINT IF EXISTS file_links_links_array_check;
        ALTER TABLE public.file_links
            ALTER COLUMN links DROP DEFAULT;
        ALTER TABLE public.file_links
            ALTER COLUMN links TYPE TEXT[] USING links::text[];
    ELSIF links_type <> '_text' THEN
        RAISE EXCEPTION
            'Unsupported public.file_links.links type during migration: %', links_type;
    END IF;

    ALTER TABLE public.file_links
        ALTER COLUMN links SET DEFAULT ARRAY[]::text[];
    ALTER TABLE public.file_links
        DROP CONSTRAINT IF EXISTS file_links_links_array_check;
    ALTER TABLE public.file_links
        ADD CONSTRAINT file_links_links_array_check
        CHECK (array_position(links, NULL::text) IS NULL);
END;
$file_links_to_text_array$;
