# StoreLimitless Upload and Ingestion Architecture Audit

**Audit date:** 2026-12-10  
**Audited branch:** `main`  
**Audited revision:** `1d4a5d1eae0d8a05c7fc3bbff6e57f6f53343cde`  
**Scope:** Historical read-only architecture audit for Global Upload Manager Phase 1. Its ticket-era call paths are superseded by the Phase 10 migration.

> **Historical baseline (superseded):** This document records a pre-migration architecture observed during Phase 1. Its ticket-based API paths, torrent aggregate admission, rolling windows, and source-specific scheduler descriptions are not current implementation guidance. Phases 2–10 migrated sources to canonical per-file tasks. For current invariants and call paths, use `AGENTS.md` and the Upload Manager sections in `README.md`.
>
> **Phase 6 status (2026-12-10):** Torrent files now enter the global queue independently through `core/torrent/tasks.py`. The native libtorrent adapter serializes handles per torrent, applies and awaits file-priority changes, keeps boundary-piece part-file bytes inside the admitted task root, flushes/removes native handles before upload or cleanup, and retains the reservation until the root is removed. Native storage behavior is covered by `tests/test_torrent_storage_safety.py`. The obsolete aggregate-exclusive torrent admission and torrent-local rolling disk allocator have been retired.

## 1. Phase 1 historical baseline (pre-migration)

StoreLimitless already has a process-local, filesystem-aware admission scheduler in `core/ingestion/queue.py`. It maintains waiting tickets and active disk leases, computes usable capacity from the transfer filesystem, admits fitting reservations, exposes live queue positions, and releases leases when ticket contexts exit. This is a substantial reusable foundation, not a blank slate.

The current design is nevertheless not yet the requested one-global-file-task scheduler:

- Browser file uploads and top-level remote imports enter the shared admission queue as individual jobs.
- HTTP directory imports and other grouped imports create per-member workers and per-file tickets, but their parent/group lifecycle and local worker limits remain separate.
- A single torrent import is admitted as one exclusive parent ticket. Its selected files are staged through torrent-specific rolling windows and a second internal byte-budget allocator, rather than being independently admitted as ordinary global file tasks.
- Unknown-size admission has two policies: guarded HTTP may share an unknown-size lease under restrictions, while unguarded/native unknown-size work blocks other admission.
- Queue positions are scheduler ticket positions, then projected into parent/member batch metadata for the UI. They are not a universal rank over every source's individual file tasks.

The safest migration is incremental: preserve the current scheduler's proven filesystem safety, cancellation draining, and upload-state contracts while introducing a canonical per-file task lifecycle and moving source adapters onto it. Torrent rolling-window mechanics should remain a source-local staging implementation only where necessary; its independent exclusive disk admission and competing reservation accounting should be retired only after its per-file tasks are admitted globally.

## 2. Current architecture

### 2.1 Main layers

| Layer | Current responsibility |
|---|---|
| `backend/server/routers/uploads.py` | Browser upload registration, ticket admission, upload-session creation, chunk reception, and background worker lifecycle. |
| `backend/server/routers/upload_links.py` | Direct HTTP, HTTP directory, Google Drive, YouTube, playlist, torrent, and StoreLimitless-copy import initiation and source dispatch. |
| `backend/server/routers/upload_batches.py` | Parent batch creation/append, listing, pause/resume/cancel, per-item cancellation, and dismissal APIs. |
| `backend/server/services/upload_state.py` | Process-local job/batch/session metadata, ownership-scoped listing, progress reconciliation, task tracking, and queue-position projection. |
| `core/ingestion/queue.py` | Process-wide ticket registry, disk admission scheduler, active leases, capacity checks, guarded staging, unknown-size handling, and queue positions. |
| `core/ingestion/groups.py` | Grouped-import member tasks, member cancellation/status, size-probe concurrency, and per-member ticket lifecycle. |
| `core/ingestion/http_directory.py` | HTTP directory member enumeration, per-file import workers, aggregate progress, and group-level status. |
| `core/ingestion/space_estimate.py` | HTTP/source size probes and torrent aggregate/per-file peak estimate. |
| `core/ingestion/download.py` | Direct HTTP and Google Drive staging/download under an ingestion ticket; feeds staged/growing content into storage upload. |
| `core/ingestion/sources.py` | Source-specific transfer implementations, including torrent orchestration, YouTube, and staging/cleanup logic. |
| `core/transfer.py` | Shared file-to-Discord upload and link-upload dispatch, including admission for ordinary file uploads. |
| `core/torrent/window.py` | Native torrent piece-window creation, verification, retirement, and bounded lookahead. |
| Frontend upload hooks/components | Parent-batch polling, browser chunk transfer coordination, queue/status presentation, pause/cancel controls, and tray history. |

The application is intentionally one backend process with process-local transient coordination. This scheduler coordinates tasks only within that process and the shared transfer filesystem. It does not coordinate separate deployments or independent backend processes.

### 2.2 Current admission controller

`core/ingestion/queue.py` contains the central scheduler:

- `_waiting` stores pending private `_IngestionUploadTicket` records.
- `_active_leases` stores granted `DiskLease` objects.
- `_admission` serializes capacity/admission changes; it does not serialize the actual transfers.
- `_schedule()` samples filesystem capacity, selects a fitting waiting ticket, creates its lease, and wakes the ticket waiter.
- `reservation_bytes(size)` adds allocation and metadata overhead (at least 16 MiB, or 1% for larger files).
- `usable_disk_capacity()` subtracts the configured safety reserve from transfer-filesystem total capacity.
- Active lease accounting samples both reserved budgets and actual allocated staging usage.
- A per-ticket heartbeat detects lost leases and cancels the owning task.
- A process lock and explicit scheduler startup/shutdown guard against accidentally treating stale reservations as live after an unclean backend lifecycle.

This controller is the strongest reusable foundation for the final architecture. It already supports multiple simultaneous leases when their budgets fit. Its API is ticket-oriented and can be evolved toward canonical file-task IDs without discarding the filesystem safety mechanisms.

### 2.3 Task and parent-job creation points

The audited creation paths are:

1. **Browser upload batch:** `upload_batches.py:create_upload_batch` creates one parent tray batch and its item descriptors. The browser then starts individual items through `uploads.py:upload_file`. Each browser file gets a job ID, registered job/session state, and an `enqueue_ingestion_upload(..., size=file_size)` ticket. The worker enters `ingestion_upload_slot` before creating the receiving session and processing chunks.
2. **Direct link/import parent:** `upload_links.py:upload_link` creates a link-import job and a background `run_upload_job` task. It performs source inspection/estimation, then enqueues one ticket for the import. The source generator runs under that lease.
3. **HTTP directory group:** `http_directory.py` builds an item list and creates a worker for each eligible member through `groups.py`. Each member receives a ticket and enters the shared admission queue. The parent import remains the UI/progress grouping.
4. **Grouped source members:** `groups.py` owns member task creation and cancellation. Its worker calls `enqueue_ingestion_upload` per member and enters `ingestion_upload_slot`.
5. **Torrent:** `upload_links.py` creates one parent import job and one ticket marked `exclusive=True` when aggregate torrent staging exceeds usable capacity. `sources.py` also has a torrent-level ticket path for callers that enter torrent processing directly. The torrent's selected files are processed inside that admitted source operation; they do not each become independent tickets in the global queue.
6. **YouTube / Google Drive:** These are source adapters reached from the link-import job. Google Drive and direct HTTP use the download/staging path in `download.py`. YouTube media download uses its source-specific staging path and then the shared file upload pipeline. A playlist/group can fan out into grouped member jobs depending on its source flow.
7. **StoreLimitless copy:** This is a metadata/reference copy rather than a byte ingestion. The link router saves a new metadata record and reports a completed job; it does not need staging-disk admission.

The current model therefore has parent jobs and per-file workers in some paths, but not consistently for every source.

## 3. Disk reservations: acquisition, growth, and release

### 3.1 Reservation acquisition

| Path | Admission call | Reservation behavior |
|---|---|---|
| Browser file | `uploads.py` calls `enqueue_ingestion_upload` with declared file size | Known-size per-file ticket. |
| Direct HTTP / Google Drive | `download.py` calls `enqueue_ingestion_upload` when no inherited lease is active | Often initially unknown; source headers/metadata may later verify size. |
| HTTP directory | `groups.py` enqueues one ticket per member | Per-file ticket and independent lease. |
| Other grouped imports | `groups.py` member worker | Per-member ticket; parent itself is not the disk reservation. |
| Torrent | Link router/source orchestration enqueues a source-level ticket | Known peak size normally; may be exclusive and receive the available lease budget. |
| YouTube | Link/source orchestration and shared transfer path | Source-level staging and upload path; inspect the precise source flow before changing ticket ownership. |

The `ContextVar` lease inheritance in `queue.py` is significant: nested operations can observe the current lease and avoid taking a second independent reservation for the same staged payload. This prevents double-reserving a single operation but also means the ticket boundary is not always the individual file boundary.

### 3.2 Reservation growth and unknown sizes

The current implementation does not provide a general-purpose arbitrary reservation-growth API for a running task. Its main behaviors are:

- A known-size ticket reserves `reservation_bytes(size)`.
- A ticket with `size=None` receives a restricted lease. Unguarded/native unknown-size leases are treated as exclusive for admission; guarded HTTP unknown-size leases may share unreserved capacity under explicit limits.
- `require_staging_size(size)` validates the actual source size before the writer starts. If a known size exceeds the lease, it raises `ReservationSizeChanged`, allowing the caller to leave the slot and retry with a corrected reservation.
- If an unknown-size guarded source yields a real size before writing, its lease is reduced to the exact reservation and the unused capacity is returned to the scheduler.
- Guarded writers check actual logical/allocated bytes against the lease and the filesystem safety reserve. Exceeding the budget fails closed rather than silently consuming unreserved capacity.
- Media merge hooks account for the case where input and output coexist temporarily.

This is conservative and safe in important paths, but a future manager will need a first-class atomic `grow(task_id, additional_bytes)` operation for underestimated or streaming/unknown sources, with wait/cancel semantics and no unreserved writes.

### 3.3 Reservation release and staging cleanup

- The private `_ingestion_upload_slot` context owns the active lease and releases it after writers drain and staging cleanup succeeds.
- `UploadManager.cancel_file_task()` releases a waiting task or arranges release of an unused grant; it never frees an entered lease while its writer is still active.
- `run_staging_thread`, `drain_task`, and `stop_staging` prevent cancellation from releasing a reservation while a native/threaded writer may still be writing.
- Direct HTTP/Google Drive cleanup in `download.py` stops/drains download workers and removes temporary staging paths in its finalization path.
- HTTP directory workers release their member ticket after the member's download/storage pipeline completes or fails. The directory implementation explicitly requeues a member if the actual response size differs before payload upload begins.
- Torrent window cleanup retires native torrent handles and their temporary storage before that window's disk blocks are considered reusable. Successfully uploaded local staged files are removed; cleanup failures are surfaced because the disk remains occupied.
- Browser upload workers clean upload artifacts/session state after finalization or cancellation; cancellation is coordinated with database finalization locks to avoid persisting partial files.

A key invariant for the migration: release the disk reservation only after the final staging writer and all native/threaded operations have stopped and the staging allocation has actually been removed or safely handed off. A task's remote Discord upload may still be running after local staging is no longer needed, so the final manager should model the staging-resource lifetime separately from the parent job's overall UI lifetime.

## 4. Queue positions and status reporting

The scheduler's `queue_positions()` returns a snapshot of currently waiting ticket IDs in insertion order, numbered from one. It does not issue a remote call per rank.

`upload_state.py` projects those positions into per-user batch responses:

- A single-file batch can expose its job's ticket position.
- Grouped items can expose positions by deriving their member ticket IDs.
- The active browser item can be shown as ready when it has position zero and its upload session exists.
- Waiting items receive a disk-wait message and a derived `disk_waiting` status.
- Terminal history is retained independently of live scheduler state.

Frontend `useUploadJobs.js` polls `/auth/upload-batches`, maps `queue_position` and item-level `queue_position` into the UI model, and preserves the last snapshot through transient network failures. The upload tray cards use these fields to display waiting/rank status and map queued items into visible file cards.

Important UI/API constraint: queue position is currently a parent/current-item projection of ticket state, not a canonical rank for every file from every ingestion source. The future task model must preserve the current response fields or migrate all consumers together. Positions should be recomputed from live waiting file tasks, excluding active and terminal tasks.

## 5. Concurrency and competing scheduling mechanisms

### 5.1 Existing concurrency controls

- The global disk scheduler can grant multiple active leases whenever their reservation budgets fit.
- `UPLOAD_CONCURRENCY = 4` in `queue.py` is documented as a local group worker bound, not a global count-based admission limit.
- `groups.py` uses an eight-permit `Semaphore(8)` for metadata/size probes. This limits probes, not file-transfer disk admission.
- Group member workers are independent asyncio tasks and can wait concurrently for leases.
- Browser uploads have a parent batch queue in the frontend and browser chunk concurrency/retry behavior; server admission is still per browser file.
- Torrent staging has its own native window/lookahead and internal sub-allocation/parallel Discord-part upload behavior.
- YouTube download/merge and direct HTTP stream download have source-specific producer tasks that run inside their admitted source operation.
- The shared Discord upload implementation has its own chunk/part transfer concurrency and progress pipeline. That is storage throughput concurrency, not disk admission.

### 5.2 Duplicate or conflicting scheduling

The current implementation has one common ticket scheduler for many operations, but multiple layers decide what constitutes an admitted task:

1. Parent link job admission can reserve a whole torrent peak or an ordinary remote file.
2. Group member workers independently enqueue per-file tickets.
3. HTTP directory imports use a rolling set of fitting per-file leases; the group decides which child workers exist and the queue decides which fit.
4. Torrent exclusive admission reserves the entire currently available staging budget for one parent torrent. Its internal rolling window then decides which torrent files/pieces consume that budget.
5. Browser batches have a separate frontend sequential item queue, while each active file must still wait for backend disk admission.
6. Source probes and transfer chunk workers have separate concurrency controls, correctly distinct from disk admission but easy to confuse with scheduler limits.

The largest conflict with the target architecture is torrent: it occupies one global queue slot/lease and internally manages multiple selected files, rather than submitting those files as peers in the global file-task queue. The HTTP directory group is closer to the target because each member is separately admitted, but its parent and group orchestration are still source-specific.

### 5.3 Torrent rolling-window and exclusive admission

Torrent behavior is deliberately specialized:

- `space_estimate.py` computes aggregate selected torrent requirements and the largest individual-file peak, including torrent piece-boundary overhead.
- If the aggregate reservation exceeds usable capacity, the link router marks the torrent ticket exclusive after verifying that each selected file can fit individually.
- The scheduler waits for active leases to drain, then grants the exclusive torrent ticket the available lease budget.
- `sources.py` detects the exclusive lease and uses a byte-budgeted rolling file window. Individual staged files are retired after their upload completes; the next files can then use the released internal budget.
- `torrent/window.py` uses bounded piece windows, verifies downloaded bytes, retires native handles, and protects against reusing storage before native deletion completes.

This allows torrents whose aggregate selected size exceeds the disk budget, but it blocks unrelated users' uploads for the duration of the exclusive torrent. The final manager should keep the useful per-file/per-piece bounded staging mechanics while moving each file's peak requirement into ordinary global admission. That allows unrelated files to use capacity concurrently and removes the exclusive parent lease and its competing internal disk budget. Do not remove torrent windowing itself until an alternative preserves its bounded native storage guarantees.

## 6. Cancellation, retries, failures, and cleanup

- Browser upload cancellation updates parent/item state, cancels active browser requests/workers, and cleans uncommitted session/chunk artifacts. Database finalization is protected by operation locks.
- Link imports are tracked as background tasks. Cancellation closes the async source generator; torrent generator finalization pauses/removes native work and cancels associated upload tasks.
- Group cancellation marks queued/waiting members skipped and active members cancelled, then cancels their asyncio tasks.
- Queue ticket cancellation handles waiting tickets separately from entered leases.
- Heartbeat loss cancels the owning task. Scheduler shutdown expects callers to drain jobs first; if active leases remain, it fails closed and requires restart rather than clearing reservations unsafely.
- Direct-link imports retry admission up to three times when `ReservationSizeChanged` reports a changed size, provided the source has not started writing payload bytes.
- HTTP directory members release the old lease and requeue after a size mismatch before upload begins.
- Torrent window retirement is shielded/drained so a cancelled native operation cannot leave a handle writing into storage that has been reassigned.
- Failed staging cleanup must not be treated as freed capacity. The physical filesystem remains the final safety boundary.

Potential migration hazard: task cancellation, staging cleanup, lease release, and parent UI terminal status are currently spread across routers, source generators, group workers, and queue context managers. The new manager must become the single owner of task admission and reservation lifetime without weakening these cleanup barriers.

## 7. Frontend assumptions and API compatibility

The frontend currently models a parent upload batch as the primary tray item and expands browser-file batch members for presentation. It assumes:

- Batch creation and append are distinct from starting a file transfer.
- A batch can contain many browser files, but a remote link import is one source per batch.
- Status values include queued/uploading/paused/completed/error/cancelled, with item-level states such as waiting_slot, connecting, downloading, waiting_upload, uploading, skipped, and cancelled.
- Queue position is exposed as `queue_position` at batch/current-job level and on individual grouped items.
- The frontend polls the batch endpoint (normally on a one-second cadence while active), stores a shared snapshot for the browser upload worker, and mirrors pause/resume/cancel actions across devices connected to the same backend.
- A temporary status-request failure does not mean an upload has stopped; the hook preserves the last server snapshot.
- Browser item ordering and local optimistic state are maintained in the client while backend batch state is authoritative for reconciliation.
- The tray supports parent cancellation, individual queued-item cancellation, pause/resume, dismissal, and clearing terminal history.

The final scheduler should not leak its internal task representation directly into the existing UI. Keep parent batch IDs and source metadata as presentation/grouping data, and adapt global task status/position into the current API shape until the frontend is intentionally migrated.

## 8. Reusable components

| Component | Reuse recommendation |
|---|---|
| `queue.py` filesystem capacity sampling and safety reserve | Keep and centralize behind the final manager. |
| `DiskLease` / ticket heartbeat and fail-closed cancellation | Reuse the ownership/heartbeat concept; evolve ticket into a canonical file task/reservation record. |
| `reservation_bytes` | Keep the overhead policy initially; make it testable/configurable only if a later phase calls for it. |
| Guarded writer and actual allocation checks | Retain as the final safety net against incorrect source estimates. |
| `require_staging_size` | Reuse the pre-write size verification; extend with atomic reservation growth for live underestimated sources. |
| `run_staging_thread` / `drain_task` | Preserve cancellation safety for native/threaded producers. |
| `groups.py` parent/member lifecycle and terminal status handling | Keep parent grouping/progress semantics; replace member-local scheduling with task submission to the manager. |
| `space_estimate.py` source metadata probes | Keep as adapters/estimators, not admission authorities. |
| `http_directory.py` member enumeration and aggregate progress | Keep source enumeration/progress; submit each file independently. |
| `torrent/window.py` verified piece-window staging and retirement | Keep as a torrent adapter's bounded staging primitive, but remove its independent competing admission budget when global file tasks own reservations. |
| `upload_state.py` ownership-scoped batch/job state and API projection | Keep as parent-job/UI state; connect it to manager task events/snapshots. |
| Frontend batch tray and polling model | Preserve parent presentation and current API contract during migration. |

## 9. Migration risks and invariants

1. **Double reservation:** Nested `ContextVar` inheritance currently prevents nested download/upload calls from taking duplicate leases. A new task API must explicitly define lease propagation and reject accidental duplicate reservation for one file.
2. **Early release:** A lease must not be released while a thread, native torrent handle, writer, or cleanup task can still allocate staging bytes.
3. **Remote upload versus local staging lifetime:** Discord upload can continue after a local file is no longer needed, or staging may need to remain until the storage pipeline consumes it. The manager should release on verified staging cleanup, not merely on a generic job completion event.
4. **Torrent aggregate semantics:** Rejecting a torrent because aggregate size exceeds capacity would regress existing behavior. Admission must be per file and bounded by the largest individual peak, with torrent piece overhead preserved.
5. **Unknown sizes:** Treating every unknown source as globally exclusive would unnecessarily serialize safe HTTP streams; treating every unknown source as freely shareable risks overcommit. Growth must atomically acquire extra capacity before writes.
6. **HTTP size mismatch:** Keep source re-probing and retry semantics before the first staged byte. After writing starts, grow the reservation or fail safely; do not silently restart over a partial file.
7. **Parent/child cancellation:** Cancelling a parent must cancel all waiting and active children and await cleanup. Cancelling one child must not incorrectly terminate siblings or mark the parent terminal prematurely.
8. **Fairness and queue position:** Current fitting-job bypass can let smaller tasks pass older large tasks. Preserve or deliberately revise that policy; make positions reflect the actual global waiting file tasks.
9. **User isolation:** The scheduler is process-global across users, while job listing and authorization are user-scoped. Never expose another user's task names, IDs, or source URLs through queue snapshots.
10. **Single-process boundary:** In-memory scheduling is valid only while one active backend process shares the transfer filesystem. Do not claim cross-deployment coordination.
11. **Browser chunk lifecycle:** The browser may have uploaded chunks waiting for server-side finalization; admission must occur before accepting/staging data and cleanup must remain idempotent.
12. **Transient restart semantics:** Scheduler tickets/reservations disappear on process restart; durable file metadata remains PostgreSQL-authoritative. Reconcile abandoned staging directories safely rather than resurrecting stale leases.
13. **API compatibility:** Existing clients expect parent batches, item states, pause/resume/cancel endpoints, and `queue_position`. Introduce the manager behind these contracts first.
14. **Concurrency separation:** Do not conflate disk admission with Discord part-upload parallelism, HTTP probe limits, YouTube process concurrency, or torrent piece lookahead.

## 10. Recommended final architecture

Introduce one process-wide `UploadManager` (name illustrative) with these responsibilities:

- Own a single queue of canonical file tasks across all users and all ingestion sources in this backend process.
- Own the only staging-disk admission controller and reservation ledger.
- Compute usable staging capacity from the actual transfer filesystem, subtracting safety reserve and accounting for current allocated bytes and active reservations.
- Admit a file task when its peak staging reservation fits; do not reject a parent source because the sum of its child file sizes exceeds capacity.
- Support known-size reservation, unknown-size admission with safe bounded initial budget, and atomic reservation growth before additional writes.
- Track task lifecycle: created, queued, admitted, staging, staged/handed-off, completed, failed, cancelling, cancelled.
- Release disk reservation only after the staging resource is safely retired/removed or handed off to a downstream operation that no longer requires local bytes.
- Recompute waiting positions from the live global file-task queue.
- Provide parent job/group IDs as optional metadata only; parent jobs do not reserve disk or own scheduler slots.
- Provide source adapters for browser, direct HTTP, HTTP directory, Google Drive, YouTube/playlist, and torrent. Adapters discover/stream/process content but do not run independent disk schedulers.
- Preserve source-specific transfer primitives such as HTTP streaming, YouTube muxing, Discord chunk upload, and torrent piece windows.
- Make cancellation/failure idempotent and await all writers/native operations before releasing reservations.
- Expose a stable manager API and read-only snapshots/events to `upload_state.py`; keep account authorization and parent batch presentation outside the manager.

The manager is process-global, not deployment-global. Independent backend deployments have independent queues and reservations.

## 11. Recommended dependency order for subsequent phases

The following sequence minimizes simultaneous changes to scheduler ownership and user-visible contracts:

1. **Phase 2 - Contract and lifecycle specification:** Define task IDs, parent IDs, states, staging lifetime, task events, reservation API, queue ordering/fairness, and source-adapter interface. Map every existing ticket caller before implementation.
2. **Phase 3 - Manager core:** Implement the canonical process-local task registry, global waiting queue, reservation ledger, capacity sampling, atomic growth, queue positions, and lifecycle tests. Do not migrate sources yet.
3. **Phase 4 - Compatibility bridge:** Adapt the existing ticket API to delegate to the manager, preserving `enqueue_ingestion_upload`, `ingestion_upload_slot`, cancellation semantics, and current UI queue projections while callers are migrated.
4. **Phase 5 - Browser and ordinary file uploads:** Make each browser file a canonical task, preserving batch/session/finalization and chunk-transfer behavior.
5. **Phase 6 - Direct HTTP and Google Drive:** Move staging and source-size verification/growth onto manager tasks.
6. **Phase 7 - HTTP directory and grouped imports:** Retain parent grouping/progress but submit each member as an independent task; remove source-specific rolling admission.
7. **Phase 8 - YouTube and playlists:** Separate parent/playlist grouping from per-video file tasks while preserving download, mux, and upload stages.
8. **Phase 9 - Torrent integration:** Convert each selected torrent file to a global task; preserve verified bounded piece windows; retire exclusive parent admission and the torrent-local disk reservation allocator only after equivalence tests pass.
9. **Phase 10 - Unified status/API/frontend projection:** Ensure parent batches aggregate child task state and positions without changing supported client behavior unexpectedly.
10. **Phase 11 - Remove obsolete scheduling paths and harden:** Delete compatibility wrappers and source-specific admission only after all callers are migrated; add cross-source contention, cancellation, unknown-size growth, large aggregate torrent, and cleanup-failure tests.

The exact phase boundaries may be adjusted after the next prompt, but dependencies should remain: define contracts, test manager core, migrate simple sources, migrate grouped sources, migrate torrent last, then remove compatibility code.

## 12. Audit validation and limitations

This document was prepared by reading the current `main` branch source, including:

- `AGENTS.md` and `README.md`
- `core/ingestion/queue.py`, `groups.py`, `sources.py`, `http_directory.py`, `space_estimate.py`, `download.py`, and `core/transfer.py`
- `core/torrent/window.py` and `core/torrent/pipeline.py`
- `backend/server/routers/uploads.py`, `upload_links.py`, `upload_batches.py`, and `backend/server/services/upload_state.py`
- `frontend/src/pages/dashboard/hooks/useUploadJobs.js`, `components/UploadJobsTray.jsx`, and `components/UploadJobCards.jsx`

The Phase 7 baseline audit above was source-based and did not claim runtime performance measurements. Phase 8 adds implementation and regression tests; its execution status is determined by the GitHub Actions checks for the Phase 8 commit, not by this source audit. No production service or database was contacted.


### Phase 8 reliability contract

- Cancelling or externally failing an active file task sets its lease stop flag and cancels the owning coroutine immediately. The task's admission context remains responsible for draining browser chunk ingress, joining threaded/native producers, and cleaning its unique staging root.
- An active disk reservation is removed only after the owner exits and staging cleanup succeeds. Cleanup is idempotent. If cleanup fails, the active lease remains registered and the scheduler fails closed; occupied bytes are never credited back to waiting work.
- Incremental reservation growth is an absolute per-task budget update under the global admission lock. Guarded writes wait for additional capacity before writing bytes; cancellation wakes the waiter and prevents the write. Media-processing estimates include the input and output files coexisting at peak.
- Failed and cancelled attempts can be retried only after their previous ticket, owner, lease, and staging cleanup have drained. Retry resets transient progress and error fields. Completed and skipped tasks remain terminal, preventing accidental re-download of durable files.
- Fairness uses per-account active lease limits, size-aware fitting admission, bounded bypass, and queue-head aging. The per-account limit prevents a single large batch from consuming all active staging slots.
- The task/parent registry, queue ranks, reservations, and progress are process-local and are discarded on backend restart. PostgreSQL file metadata and Discord storage references remain durable and are not modified by scheduler reset. A graceful shutdown drains active work before releasing the filesystem lock; an unclean shutdown may leave staging artifacts that require startup cleanup.

## Phase 9: single admission authority audit

The repository has one staging-disk admission scheduler in core/ingestion/queue.py. UploadManager owns canonical file-task and parent-job state; its private scheduler owns the only waiting queue, disk-capacity sampling, size-aware admission, per-user active lease limit, queue ranks, incremental reservation growth, and lease release.

All source families were checked against their task-entry paths:

- Browser uploads and browser batches register direct file tasks in backend/server/routers/uploads.py and upload_batches.py.
- Direct HTTP and HTTP directory children use the manager; directory entries are registered and admitted individually through group_file_slot.
- Torrent files are registered as individual children and admitted through group_file_slot; torrent session/handle locks remain source lifecycle controls, not disk admission.
- Google Drive files/folders and YouTube files/playlists use manager file tasks or grouped child tasks. Native yt-dlp/FFmpeg writes are guarded by the active manager lease and incremental growth hooks.
- Generic local staging uploads, direct downloader entrypoints, clipboard uploads, and directory chunk writers previously used the low-level ticket API. That API is now a compatibility adapter over UploadManager.register_file_task and UploadManager.admit_file_task; it creates no independent scheduler or queue.

Guarded unknown-size tasks receive a 64 MiB initial lease and grow it through the manager before each over-budget write; the scheduler can admit other fitting work while that task grows. Only unguarded unknown-size producers retain conservative exclusive admission. guard_disk_space, guard_reserved_space, require_staging_size, grow_staging_reservation, and max_staging_file_size are enforcement/estimation helpers used under the active manager lease. They do not grant admission. core/ingestion/streaming.py has a bounded in-memory chunk budget, not a disk reservation system. Group worker tasks, HTTP listing probe semaphores, Discord chunk transfer slots, and torrent session locks bound non-disk resources and are intentionally retained.

HTTP directory and torrent workers do not implement source-specific rolling disk windows. They submit every file as an individual task; the central scheduler decides which tasks fit. No source maintains its own queue-position calculation: displayed positions are derived from the manager's live waiting queue.

Concurrency invariant: a file task must obtain its manager lease before any staging write; every guarded or native writer must remain within that lease, and the lease is not reusable until the producer has drained and its task staging root has been cleaned. Source-level semaphores may limit network or metadata concurrency, but may not reserve staging disk.

---

## Phase 10: final Global Upload Manager architecture (2026-12-10)

This section is the current implementation reference. Sections 1–12 above preserve the original Phase 1 read-only audit as historical context; their descriptions of the pre-migration scheduler and source-specific admission are not current behavior.

### Single admission authority

- `core/ingestion/queue.py` contains the only process-wide staging-disk admission scheduler (`_schedule`), waiting registry, active lease registry, capacity sampler, reservation-growth path, and lease-release path.
- The process-wide `upload_manager` owns canonical `FileTask` and `ParentSourceJob` records. Every staged file has one task ID and one manager ticket/lease. Parent jobs aggregate children and progress; they never reserve disk.
- The no public module-level ticket adapter remains for auxiliary single-file staging entry points. It delegates registration, admission, cancellation, and release to the same manager and creates no second scheduler. New source code must use `upload_manager` directly.
- The scheduler is process-local and guarded by a filesystem ownership lock on supported desktop/server deployments. The supported boundary is one active backend process per transfer filesystem.

### Source coverage

| Source | Current task boundary |
|---|---|
| Browser uploads | One manager task per browser file; browser batch is parent-only. Chunk ingress is drained before cleanup and lease release. |
| Direct HTTP | One deferred task per file; source size is probed before admission and a corrected pre-write size requeues the same task. |
| HTTP directories | One child task per selected file; directory aggregate size is never admitted. |
| Torrent | One child task per selected torrent file under a parent torrent job; aggregate torrent size is ignored for admission. |
| Google Drive | One task per file, including folder members; guarded gdown writes grow reservations before exceeding the grant. |
| YouTube | One task per video, including playlist members; input streams and mux output are included in peak staging estimates and media hooks grow reservations through the manager. |
| Auxiliary staged files | Clipboard, editable text, generic transfer, and direct downloader entry points use manager-backed file tickets through `upload_manager.file_task_slot()`. |

### Capacity and reservation rules

- The scheduler samples the actual transfer filesystem's free and total space. It keeps a safety reserve of 512 MiB to 2 GiB (2% of total, clamped), and each known-size reservation adds at least 16 MiB or 1% allocation overhead.
- Admission subtracts outstanding unallocated reservation bytes from measured free space. It samples allocated bytes in each active task root conservatively so already-written bytes are not charged twice and future growth remains reserved.
- A parent or aggregate source size never causes rejection. A file is rejected when its individual peak reservation cannot fit the filesystem's usable capacity.
- Reservations represent peak simultaneous staging, not merely final output size. This includes YouTube input streams plus merge output and torrent piece-boundary part-file bytes. Torrent children reserve the selected file size plus two piece-length allowances.
- Guarded unknown-size tasks start with a 64 MiB seed reservation and can grow atomically through the global manager before the next guarded write. Their growth waits for dynamic capacity. Unguarded unknown-size producers retain conservative exclusive admission until a verified size or safe guard is available.
- A reservation is released only after the producer, browser ingress, threaded/native writer, and source-specific cleanup have drained and the task staging root has been removed. Cleanup failure leaves the lease active and blocks reuse of that capacity.

### Fairness and queue snapshots

- The scheduler admits the oldest eligible task that fits. Smaller fitting tasks may bypass a blocked head, but after 30 seconds an eligible head is aged and later tasks cannot bypass it.
- Each account may hold at most three active staging leases. This is a concurrency/fairness limit, not a fixed global worker count.
- Queue ranks are recomputed from the live waiting registry. Waiting tasks receive one-based positions; admitted tasks have position zero; terminal tasks are excluded. Positions are ranks, not ETAs.
- `GET /auth/upload-batches` preserves the existing `batches` response and adds an account-scoped `queue_snapshot` with canonical tasks and parent jobs. The frontend maps manager child states, progress, and positions into the existing tray rows.
- The upload hook polls every 500 ms while active and every 5 seconds while idle. Failed status requests preserve the last snapshot and use bounded exponential retry backoff.

### Cancellation, restart, and persistence

- Cancellation marks the task, sets the lease stop signal, interrupts the owner, and drains the owning coroutine. Threaded/native producers are joined before cleanup. Waiting tasks can release immediately; an admitted task retains its reservation until the admission context exits after cleanup.
- Torrent cancellation disables file priorities, awaits native handle removal/storage cleanup, then removes the per-task staging root. The native libtorrent storage-safety test verifies piece-boundary writes and part-file containment.
- Task/parent registries, queue ranks, reservations, and progress are ordinary process memory. No Redis or SQLite scheduler state is used. A backend restart discards transient tasks and does not resume in-flight transfers. PostgreSQL file metadata and Discord message references remain durable. An unclean exit may leave abandoned staging artifacts requiring filesystem cleanup; stale leases are never reconstructed as live reservations.

### Validation scope

The repository's automated regression workflow compiles `backend`, `core`, and `tests`; runs the Upload Manager, torrent metadata, and torrent recovery unittest modules; runs native libtorrent storage-safety tests; and runs frontend lint and production build. The frontend package currently defines no separate test script. Record the exact workflow run and commit when reporting validation; do not infer a passing result from a successful build or from source inspection.


## Phase 10 follow-up: current standalone entry points

The public module-level ticket adapters have been removed. Standalone ordinary uploads, direct YouTube imports, clipboard writes, and text-editor saves enter through `upload_manager.file_task_slot()`. Nested file-upload calls inherit the current task ID through the active lease ContextVar; they do not register another task or acquire another reservation. Direct HTTP downloads that need to discover or correct source size register a deferred canonical task, enqueue it once the source estimate is known, and use `upload_manager.admit_file_task()` for the writer lifetime. Size corrections continue to use the manager retry path. The `_IngestionUploadTicket` class and low-level ticket functions remain private scheduler internals only.
