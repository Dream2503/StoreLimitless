-- Remove upload-job idempotency storage.
-- Upload-job progress remains process-local; file metadata inserts no longer
-- deduplicate retries using a persistent upload job identifier.
DROP INDEX IF EXISTS public.uq_files_upload_job_id;
ALTER TABLE public.files
    DROP COLUMN IF EXISTS upload_job_id;
