-- Remove the unused folder-create idempotency storage.
-- Folder creation now relies on the parent-row lock and unique (path, username)
-- constraint for collision-safe name allocation.
DROP INDEX IF EXISTS public.uq_directories_create_request_id;
ALTER TABLE public.directories
    DROP COLUMN IF EXISTS create_request_id,
    DROP COLUMN IF EXISTS create_request_path;
