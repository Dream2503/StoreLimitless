# Distributed architecture audit

Audited base: main at 46cf0735ac5e52a5af6fe89934b5572b98177c5e (2026-12-15).
Scope: source-level audit of startup, process-local scheduling, source adapters, Discord storage, and persistence boundaries. This is an initial implementation audit, not a claim that all source adapters have already been ported to a worker.

## Confirmed architecture boundaries

- core/main.py main() is the desktop/server entry point. It initializes storage cache and the Discord attachment-download session, starts the Discord bot thread, constructs the FastAPI server on port 8000, optionally starts Vite, and manages the Cloudflare tunnel. It is not suitable as the secondary entry point.
- backend/server/app.py lifespan() initializes the process-local MemoryManager, starts the ingestion disk scheduler, warms torrent metadata discovery, and shuts those services down. The secondary must not import/start this application lifespan.
- backend/server/app.py validate_single_process_backend() explicitly rejects multiple backend processes. The primary must remain a single application process because jobs, sessions, progress, locks, and queue state are process-local.
- core/ingestion/queue.py owns the canonical UploadManager and its file-task/parent-job state. core/ingestion/groups.py owns the process-local FIFO GlobalTransferScheduler and child-download scheduler. The primary must retain both authorities; a remote worker must not create another application queue.
- core/ingestion/download.py routes direct HTTP(S)/Google Drive work through download_unprocessed_link() and YouTube/torrent work through download_processed_link(). These helpers currently couple source acquisition, growing-file staging, Discord upload, progress, and cleanup; they cannot simply be called remotely with an arbitrary serialized File object.
- core/ingestion/sources.py contains provider-specific source helpers, including Google Drive and YouTube processing, while torrent execution is backed by the native torrent modules and per-task staging lifecycle.
- core/discord_storage.py owns Discord client state and the shared fair upload scheduler. Discord.MAX_PARALLEL_UPLOADS is currently 8. All Discord sends must continue through Discord.upload() / Discord.upload_part(); do not introduce per-source pools.

## Ownership model for the distributed design

| Responsibility | Primary | Secondary |
|---|---:|---:|
| Authentication, frontend/API, PostgreSQL | Yes | No |
| Canonical UploadManager and queue ordering | Yes | No |
| User ownership and task admission/cancellation decisions | Yes | No |
| Worker assignment, durable dispatch attempts, result commit | Yes | No |
| Source execution, staging, download and Discord upload | No | Yes |
| Progress/event production and execution cancellation | Receives/decides | Executes/reports |
| Durable file metadata and ordered Discord references | Yes | No |

## Important gaps to resolve before dispatch integration

1. The current File and Directory models are database-facing objects. The worker protocol must carry a validated, minimal execution DTO, never a serialized model or credentials/session object.
2. The source helpers combine scheduling and execution. Introduce explicit execution adapters around the existing source-specific code, preserving the current standalone call paths.
3. Browser uploads enter through primary-facing API routes. The worker needs a bounded private staging/chunk-ingress API; the browser must continue talking only to the primary.
4. Progress is currently mutated in process-local task/progress models and exposed through the existing upload-batches API. The primary needs a single event adapter that validates job/attempt ownership and updates that canonical state.
5. Cancellation currently propagates through process-local task cancellation and source/native cleanup. Remote cancellation must be an instruction to the worker, while the primary remains authoritative and must not release its queue turn before worker cleanup is acknowledged.
6. Current upload/job state is transient. The README and application code confirm it is discarded on backend restart. The requested completed-but-uncommitted Discord result recovery therefore requires a new durable ledger and worker-side result retention; it is not available in the current implementation.
7. Discord credentials and bot initialization are currently loaded through the core runtime environment. The secondary must receive them only through its own protected server environment, never through job payloads.
8. The existing global transfer gate serializes top-level jobs, while the Discord upload scheduler separately caps part sends. The distributed design must preserve both semantics and must not reinterpret the 8-part Discord cap as top-level worker concurrency.

## Initial implementation boundary

The first slice adds deployment-mode validation, versioned protocol models, request authentication/replay protection, bounded event sequencing/deduplication, and a bounded private HTTP client. It deliberately does not dispatch jobs or start a secondary service yet. Wiring dispatch before execution DTOs, durable result handling, and source-specific cleanup contracts are established would risk duplicate Discord uploads and loss of canonical queue ownership.
