-- Convert files.description from presentation text to structured JSONB.
-- Legacy descriptions are normalized to named, typed fields; unknown strings are retained as {"text": "..."}.

SET lock_timeout = '5s';
SET statement_timeout = '30s';

CREATE OR REPLACE FUNCTION pg_temp.file_description_text_to_jsonb(value TEXT)
RETURNS JSONB
LANGUAGE plpgsql
IMMUTABLE
AS $description_converter$
DECLARE
    m TEXT[];
    result JSONB;
BEGIN
    IF value IS NULL OR btrim(value) = '' THEN
        RETURN NULL;
    END IF;

    m := regexp_match(value,
        '^[[:space:]]*([0-9]+)[[:space:]]*[x×][[:space:]]*([0-9]+)[[:space:]]*px[[:space:]]*[·•][[:space:]]*(~)?([0-9]+):([0-5][0-9]):([0-5][0-9])[[:space:]]*$');
    IF m IS NOT NULL THEN
        result := jsonb_build_object(
            'width', m[1]::INTEGER,
            'height', m[2]::INTEGER,
            'duration_seconds', m[4]::INTEGER * 3600 + m[5]::INTEGER * 60 + m[6]::INTEGER
        );
        IF m[3] = '~' THEN
            result := result || '{"duration_estimated":true}'::jsonb;
        END IF;
        RETURN result;
    END IF;

    m := regexp_match(value,
        '^[[:space:]]*([0-9]+)[[:space:]]*[x×][[:space:]]*([0-9]+)[[:space:]]*px[[:space:]]*$');
    IF m IS NOT NULL THEN
        RETURN jsonb_build_object('width', m[1]::INTEGER, 'height', m[2]::INTEGER);
    END IF;

    m := regexp_match(value,
        '^[[:space:]]*(~)?([0-9]+):([0-5][0-9]):([0-5][0-9])[[:space:]]*$');
    IF m IS NOT NULL THEN
        result := jsonb_build_object(
            'duration_seconds', m[2]::INTEGER * 3600 + m[3]::INTEGER * 60 + m[4]::INTEGER
        );
        IF m[1] = '~' THEN
            result := result || '{"duration_estimated":true}'::jsonb;
        END IF;
        RETURN result;
    END IF;

    m := regexp_match(value,
        '^[[:space:]]*([0-9,]+)[[:space:]]+lines?[[:space:]]*[·|,][[:space:]]*~?([0-9,]+)[[:space:]]+chars?/line[[:space:]]*$',
        'i');
    IF m IS NOT NULL THEN
        RETURN jsonb_build_object(
            'lines', replace(m[1], ',', '')::INTEGER,
            'average_chars_per_line', replace(m[2], ',', '')::INTEGER
        );
    END IF;

    m := regexp_match(value, '^[[:space:]]*([0-9,]+)[[:space:]]+lines?[[:space:]]*$', 'i');
    IF m IS NOT NULL THEN
        RETURN jsonb_build_object('lines', replace(m[1], ',', '')::INTEGER);
    END IF;

    m := regexp_match(value,
        '^[[:space:]]*([0-9,]+)[[:space:]]+pages?([[:space:]]+[(]saved[)])?[[:space:]]*$',
        'i');
    IF m IS NOT NULL THEN
        result := jsonb_build_object('pages', replace(m[1], ',', '')::INTEGER);
        IF m[2] IS NOT NULL THEN
            result := result || '{"saved":true}'::jsonb;
        END IF;
        RETURN result;
    END IF;

    m := regexp_match(value, '^[[:space:]]*([0-9,]+)[[:space:]]+slides?[[:space:]]*$', 'i');
    IF m IS NOT NULL THEN
        RETURN jsonb_build_object('slides', replace(m[1], ',', '')::INTEGER);
    END IF;

    RETURN jsonb_build_object('text', value);
END;
$description_converter$;

DO $description_type_migration$
DECLARE
    current_type TEXT;
BEGIN
    SELECT t.typname
    INTO current_type
    FROM pg_catalog.pg_attribute AS a
    JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
    WHERE a.attrelid = 'public.files'::regclass
      AND a.attname = 'description'
      AND a.attnum > 0
      AND NOT a.attisdropped;

    IF current_type IS NULL THEN
        ALTER TABLE public.files ADD COLUMN description JSONB;
    ELSIF current_type <> 'jsonb' THEN
        ALTER TABLE public.files
            ALTER COLUMN description TYPE JSONB
            USING pg_temp.file_description_text_to_jsonb(description::TEXT);
    END IF;
END;
$description_type_migration$;

DROP FUNCTION pg_temp.file_description_text_to_jsonb(TEXT);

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
    'Structured file metadata JSON object. Common keys: width, height, duration_seconds, pages, slides, lines, average_chars_per_line.';
