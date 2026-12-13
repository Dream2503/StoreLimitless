# Phase 0: Global Upload Concurrency and Progressive Torrent Ingestion

**Audit date:** 2026-12-10  
**Repository:** `Dream2503/StoreLimitless`  
**Audited branch:** `main`  
**Audited HEAD:** `2e2c553eb7ae3bddd6c4c64a77b2b5d2a06de2ad`  
**Scope:** Read-only implementation audit and design. No application code or runtime behavior is changed in this phase.

## Executive findings

1. **The actual Discord send limit is already process-global at the storage boundary.** `Discord.upload()` acquires the class-level `Discord._upload_slots` semaphore, initialized from `Discord.MAX_PARALLEL_UPLOADS = 48`. Every current direct `storage.upload()` call found in the repository resolves to the same `Discord` class. The semaphore is therefore shared across browser, local-file, HTTP, Google Drive, YouTube, grouped, and torrent transfers in the single-backend-process architecture.
2. **The 48 limit is duplicated at producer/memory layers, not consistently expressed as one part scheduler.** `upload_growing_file()` creates up to 48 child tasks per invocation. `chunk_payload_slot()` separately caps in-memory chunk payloads at 48 per (event loop, storage class). The Discord semaphore independently caps actual sends at 48. Multiple files can each create pending part tasks, but the storage semaphore prevents more than 48 Discord sends at once.
3. **Torrent is the exception in scheduling behavior.** `core/torrent/tasks.py` uploads its parts in a sequential `for` loop and calls `storage.upload()` directly (inside `chunk_payload_slot`). It is still protected by the same Discord semaphore, but a single torrent file never uses multiple upload slots.
4. **Torrent downloads are not parallel within one submission today.** Child files have separate Upload Manager tasks/reservations and can overlap upload with the next file's native download, but a shared `native_lock` encloses each file's entire native download and handle lifecycle. Only one selected file per submission is downloading through libtorrent at a time.
5. **Torrent upload is not progressive today.** The current worker waits until all pieces for the selected file are present, flushes native writes, disables that file's priority, removes the native handle, then uploads the complete staged file sequentially.
6. **The existing per-file task and disk-reservation model should remain authoritative.** Do not reintroduce torrent aggregate reservations, a second torrent disk allocator, or unsafe shared staging roots.

## 1. Audited entry points and transfer paths

| Source | Entry path | Part-upload path and current behavior |
|---|---|---|
| Browser local files / browser folders | `backend/server/routers/uploads.py` registers a canonical browser `FileTask`; `backend/server/services/upload_state.py` runs the producer and `file_upload()`. | `file_upload()` -> `upload_growing_file()`. Browser ingress sends 1 MiB ranges (up to 8 requests concurrently); the backend exposes only the contiguous committed prefix to the growing-file uploader. Browser batch items are currently presented/run sequentially, while parts of the active file upload concurrently. |
| Ordinary local/staged file uploads | `core/transfer.py:file_upload()`; callers include account/directory operations and upload-state browser workers. | `upload_growing_file()`, with up to 48 part tasks per invocation. |
| Direct HTTP imports | `core/transfer.py:link_upload()` -> `core/ingestion/download.py:download_unprocessed_link()`. | HTTP response is streamed to a growing staging file while `upload_growing_file()` uploads complete 10 MiB parts. |
| Google Drive single-file imports | `download_unprocessed_link()` identifies Drive metadata, then `download_google_drive_file()` writes through the growing staging path. | Same growing-file uploader; upload can overlap source download. |
| HTTP directory imports | `core/ingestion/http_directory.py` creates per-file group workers; each uses `group_file_slot()` and `download_unprocessed_link()`. | Each admitted child uses the growing-file uploader; several child downloads/uploads can overlap subject to manager admission. |
| Google Drive folder imports | Folder source enumerates selected children and creates per-file group work; child download uses the Drive staging path. | Per-file storage upload uses the shared `file_upload()`/growing-file pipeline after source staging. |
| YouTube single video | `link_upload()` -> `download_processed_link()`; yt-dlp and optional merge/mux produce a staged output before `file_upload()`. | Storage upload uses `upload_growing_file()`, but YouTube media download/processing is not a progressive Discord upload of its output. |
| YouTube playlists / grouped videos | `core/ingestion/youtube_playlist.py` creates one child task per selected video and reuses the single-video pipeline. | Per-child `file_upload()` uses the shared growing-file uploader after media processing. |
| Torrent imports | `link_upload()` -> `core/ingestion/sources.py:download_torrent()` -> `core/torrent/tasks.py:download_torrent_tasks()`. | Direct sequential part loop calls `storage.upload()`; no use of `upload_growing_file()` or parallel per-file part tasks. |
| Other storage rewrites/copies | Repository call-site search also found `file_upload()` callers in account and directory routes. StoreLimitless metadata/reference copy is not a byte upload. | Calls that actually write Discord parts use `file_upload()` or one of the two direct `storage.upload()` call sites identified below. |

### Exhaustive Discord part-send call sites

Repository-wide GitHub code search for `storage.upload(` found exactly two call sites:

- `core/transfers/progress.py`: `upload_growing_file.upload_part()`.
- `core/torrent/tasks.py`: sequential torrent part loop.

The only `channel.send(file=...)` call and the only `_upload_to_channel()` caller are inside `core/discord_storage.py`; `Discord.upload()` is the common gate. No other direct Discord attachment-send path was found in the repository search.

## 2. Current concurrency controls

| Control | Current value | Scope / interpretation |
|---|---:|---|
| `Discord.MAX_PARALLEL_UPLOADS` / `Discord._upload_slots` | 48 | **Authoritative actual Discord-send cap.** Class-level semaphore on the API event loop; all current storage upload paths converge here. |
| `chunk_payload_slot()` in `core/transfers/progress.py` | 48 | Separate in-memory payload semaphore keyed by (event loop, storage class). Both current `storage.upload()` call sites acquire it before sending. It is not the network-send gate. |
| `upload_growing_file()` task fan-out | 48 per invocation | Per-file local cap on outstanding part tasks. It is not a global cap. Many active files can have many waiting part tasks, while only 48 can enter Discord sends. |
| `MAX_ACTIVE_PER_USER` in `core/ingestion/queue.py` | 3 | Current per-account active file-task admission cap. This is a separate count cap from disk capacity and can limit one account to three admitted file tasks even when more disk capacity is available. The target requirement is capacity-driven parallel torrent files; this policy must be explicitly reviewed rather than mistaken for the 48 part limit. |
| `UPLOAD_CONCURRENCY` in `core/ingestion/queue.py` | 4 | Defined as a local group-worker bound, but repository-wide search found no active use beyond its definition. It does not control Discord part uploads. |
| `groups.py:probe_size()` | 8 | Metadata/size-probe semaphore only; it does not limit payload uploads or disk writes. |
| `core/file_metadata.py:inspection_slots()` | caller-configured | Metadata inspection concurrency, not Discord upload concurrency. |
| Browser chunk ingress | 8 | Frontend-to-backend 1 MiB request concurrency. This is not the backend-to-Discord part-upload count. |
| Discord attachment reads | 4 download tasks; HTTP connector limit 16 | Download/streaming controls, unrelated to upload sends. |

### Permit and retry behavior

- `Discord.upload()` acquires the global semaphore before channel selection and retains that permit until `_upload_to_channel()` returns or raises.
- `_upload_to_channel()` keeps the same channel and opaque attachment name for up to five transient network/5xx attempts. Its retry sleeps happen **inside** the `Discord.upload()` semaphore context, so the permit remains occupied while that part retries. Channel in-flight accounting is released in `finally`.
- `upload_growing_file()` catches retryable `OSError` around `storage.upload()`, releases its payload-slot context, sleeps two seconds, then retries the part. It checks pause/cancellation before retrying.
- A successful part increments `Progress.transfer` once in the event-loop collector. A failed attempt does not increment the successful-byte counter.
- `chunk_payload_slot()` and the Discord semaphore currently have the same nominal limit, but serve different purposes. Keep payload-memory bounds conceptually separate from network concurrency; do not count either as a second source-specific upload pool.

### Progress and ordered references

- `upload_growing_file()` stores returned references in a dictionary keyed by original part index. Concurrent tasks may complete out of order; the collector increments transferred bytes by the size of each newly acknowledged part, independent of completion order.
- At finalization it validates total acknowledged bytes and part count, then constructs `file.links` by sorting the original part indexes. This is the required durable ordering for reconstruction.
- Torrent currently appends references in sequential loop order and increments per-file upload bytes after each successful response. A parallel torrent implementation must switch to index-keyed results and only persist the complete ordered list after all expected parts have succeeded.
- Browser chunk ingress separately tracks merged ranges and a contiguous prefix. Do not confuse bytes received out of order by the browser with a complete storage part that is safe to upload.

## 3. Global upload scheduling design

### Required invariant

There must be one process-wide authority for actual Discord part sends:

`active_discord_part_uploads <= 48`

This is a count of in-flight part sends across all files and sources, not 48 files and not 48 workers per file.

### Recommended design

1. Retain a single shared scheduler/gate at the Discord storage boundary. `Discord.upload()` is the narrowest common boundary and already protects all currently discovered send paths.
2. Treat `Discord.MAX_PARALLEL_UPLOADS = 48` as the one authoritative configuration. Remove duplicated interpretations of this value as independent per-file upload limits; local producer buffering may remain bounded but must not define network concurrency.
3. Every ready part from every source must submit to the same gate immediately. A caller must not wait for its file to fill a 48-part batch. If only one part is ready globally, it should occupy one slot immediately; each newly freed slot should admit the next ready part.
4. Prefer a central ready-part dispatcher with per-file queues and round-robin/fair selection if tests show one large file can monopolize all slots. The dispatcher must be bounded, cancellation-aware, and must not create an unbounded number of payload-bearing tasks. The storage-boundary gate remains the final safety guard for any direct caller.
5. Keep payload memory admission separate from upload-slot admission. Acquire the memory allowance before reading a chunk; hold it only while that payload is resident/in-flight; release it on success, retry handoff, failure, and cancellation. Avoid acquiring two semaphores in inconsistent order.
6. Keep each slot occupied for the full network attempt/retry lifecycle so the observed number of active Discord sends can never exceed 48. Do not release the slot during a retry while the same part is still logically occupying the upload worker.
7. Route torrent parts through the same part-upload helper used by other sources. Do not add a torrent semaphore or a per-source pool.

### Required scheduler tests

- Run 1, 7, 47, 48, 49, and many more simultaneous ready parts from mixed sources; assert the observed peak active Discord sends never exceeds 48.
- With fewer than 48 ready parts, assert all start without waiting for a batch/window to fill.
- Complete one send and assert the next waiting part starts promptly.
- Mix browser, local, HTTP/Drive, YouTube/grouped, and torrent producers; prove they share the same counter/gate.
- Hold a send in retry/backoff and prove it still owns exactly one slot; prove cancellation/final failure releases it exactly once.
- Complete parts out of order and assert progress counts each acknowledgement once and final references are sorted by original index.

## 4. Torrent native-handle constraints and parallel-download design

### Verified current behavior

- `download_torrent_tasks()` creates one libtorrent session per torrent submission and one independent Upload Manager child task/reservation/root per selected file.
- Each child reserves `file_size + 2 * piece_length` as its peak staging requirement. The Upload Manager applies its own reservation overhead and filesystem safety reserve.
- Each child creates a handle with its own unique `save_path` under its own reserved root and sets only that file's priority to 4; all other file priorities are zero.
- `native_lock` encloses the complete native handle lifetime and selected-file download. The lock is released before Discord upload, allowing one file to upload while the next admitted file downloads.
- Boundary pieces can contain bytes belonging to neighboring unselected files. libtorrent may put those bytes in its native part-file. The part-file is within the handle's `save_path`, so the two-piece allowance is charged to the active child's reservation.
- Before reading the completed staged file, the code flushes and awaits `cache_flushed_alert`, disables file priorities and awaits `file_prio_alert`, flushes again, and removes the handle. On cancellation it pauses, disables priorities, flushes, removes/deletes native storage, and drains cleanup before the manager lease exits.
- The native storage safety tests use libtorrent 2.1.3 and verify actual boundary writes, priority alerts, flush completion, handle removal, and cancellation cleanup.

### Why simply removing `native_lock` is unsafe

libtorrent's Session API documents that adding a torrent already present in that **same session** raises a duplicate-torrent error by default (or returns the existing handle if duplicate errors are disabled). Reusing one session for concurrent handles with the same info-hash would therefore not produce independent file handles: it risks sharing the existing handle, save path, file priorities, and native storage state. That would violate the per-file reservation/root isolation invariant.

The lock is therefore a correctness mechanism, not merely an accidental throughput bottleneck. Do not delete it without changing the native-session ownership model and proving isolation.

### Recommended parallel native-session model

Use one isolated libtorrent session/handle per concurrently admitted torrent child file, while reusing the already resolved immutable `torrent_info` and peer hints:

- Every child session has exactly one handle for the info-hash, one unique absolute save path inside that child's manager-reserved root, and one selected file priority vector.
- No two child handles share a session, save path, part-file, writable file, or reservation.
- Keep the per-file priority and `file_prio_alert` acknowledgement protocol. The part-file remains local to the child root and the two-piece boundary allowance remains reserved.
- Configure child sessions consistently with the current performance settings, but avoid unnecessary listener/DHT/UPnP/LSD duplication where possible. Verify peer discovery/connectivity and resource use when multiple sessions are active.
- Keep a hard, separately configurable ceiling on concurrently active native sessions if resource testing requires it; disk admission remains governed by Upload Manager reservations. Do not confuse a native-session resource ceiling with the 48 upload-part ceiling.
- A shared session with one handle and multiple selected-file priorities is **not** the recommended solution while each child needs an independent save path and reservation. A shared save root would make native part-file and cross-file allocation attribution ambiguous and would weaken the manager's per-file disk guarantees.

This is the preferred design candidate, not yet proven by the existing tests: current tests prove one selected file's boundary behavior in one session, not simultaneous same-info-hash handles across isolated sessions. Phase implementation must add and pass the concurrent-session regression before removing the current lock.

### Piece-level readiness for progressive upload

The current `file_progress(1)` polling is used as a byte counter, but a byte count is not sufficient proof that a particular 10 MiB range is complete and readable. Torrent pieces arrive out of order, and a part may cross several piece boundaries.

Use the torrent file's global byte offset and piece length to map each storage part to every libtorrent piece intersecting that part:

1. For a candidate part range `[part_start, part_end)` in file-relative bytes, translate it to torrent-global bytes using `torrent_info.files().file_offset(file_index)`.
2. Compute the inclusive piece-index range intersecting that global range.
3. Mark the part ready only when **every** intersecting piece is complete and written. The current API's `have_piece(piece)` is documented to return true only for a completely downloaded piece written to disk. Do not treat `piece_finished_alert` alone as readable: libtorrent documents that it can arrive before the piece is flushed and `have_piece()` can still be false.
4. Once ready, read exactly that file-relative range from the selected file path and validate the exact expected byte count. The adjacent-file bytes in a boundary piece remain in the native part-file and are never included in the upload payload.
5. Submit the ready part immediately to the shared 48-slot uploader. Parts may become ready and finish uploading out of order; store references by part index and persist them in sorted order only after all expected parts have succeeded.
6. Continue monitoring native download progress while upload tasks run. Do not wait for the entire file before scheduling the first ready part.

The documented `read_piece()` / `read_piece_alert` API is an alternative if direct piece buffers prove safer or faster than staged-file reads. Its completion alerts can arrive out of request order, and the returned piece buffer may be shorter than `piece_length()` for final/v2/hybrid pieces. If used, key buffers by piece index, slice only the selected file's overlap, and bound retained buffers. Do not assume alert arrival order or fixed piece size.

`file_progress(piece_granularity)` is useful for cheap monotonic progress accounting, but it reports per-file byte counts, not a ready contiguous prefix for every storage part. It must not be the sole part-readiness predicate.

### Safe staging reclamation

- Keep the Upload Manager reservation for the full lifetime of all native writes, part reads, and upload workers that may read the task root.
- A task root may be removed only after its native handle has been removed and all upload/read workers have drained; confirm the root is actually gone before releasing its reservation.
- The current implementation reclaims a whole file's staging root after every expected part is acknowledged and the database record is saved. Preserve this fail-closed order.
- Do not unlink/truncate individual ranges while a libtorrent handle still owns the file. libtorrent may still need the piece for storage operations, and the repository has no tested per-piece eviction/custom-storage contract. Progressive upload by itself does not prove that an individual staged range can safely be reclaimed early.
- If later phases require chunk-level disk reclamation before the torrent file completes, treat it as a separate storage-engine design requiring a tested custom-storage/eviction mechanism. Until then, the safe reclamation unit is the complete child file root.

## 5. Reservation, capacity, retries, and cancellation

- `upload_manager` owns the canonical per-file tasks and disk leases. Parents are grouping/progress records only.
- The scheduler samples the transfer filesystem, subtracts the configured safety reserve, admits fitting reservations, tracks actual allocated staging, and supports guarded reservation growth. `reservation_bytes(size)` currently adds at least 16 MiB or 1% overhead. Torrent tasks additionally request two piece lengths of peak boundary allowance.
- A nominal 100 GB usable staging budget therefore supports approximately 100 GB of *admitted reservation usage*, not necessarily 100 GB of raw file payload: filesystem safety reserve, per-task overhead, piece-boundary allowance, and currently allocated bytes all affect admission.
- Current `MAX_ACTIVE_PER_USER = 3` is an additional per-user count ceiling. To make torrent parallelism genuinely capacity-driven, review this cap and the scheduler's fairness policy; do not silently leave a three-task ceiling while describing admission as disk-only.
- On cancellation: stop accepting new parts, pause/stop native networking, drain any worker reading staged ranges, drain active Discord uploads, disable priorities, flush native writes as required, remove the handle/session and native storage, remove the task root, then release the lease. The exact order must ensure no native writer or upload reader can touch a deleted path.
- On failure: stop scheduling new parts, drain/cancel in-flight workers, retain the reservation until cleanup succeeds, mark the child failed, and do not persist partial ordered references as a completed file.
- On retry: reset only the drained failed/cancelled task according to existing manager rules; do not reuse a root until native ownership and previous upload workers are fully gone. Existing completed-file skipping must continue requiring exact destination/name/size and every expected non-empty Discord reference.

## 6. Test strategy and acceptance gates

### Upload scheduler

- New mixed-source stress tests assert a hard global maximum of 48 and immediate dispatch below capacity.
- Tests cover 48/49+ ready parts, fair progress between multiple files, cancellation while queued, cancellation in-flight, retry/backoff permit ownership, and exactly-once progress updates.
- Tests verify that direct `Discord.upload()` calls cannot bypass the global cap even if a producer omits a payload-memory helper.

### Torrent native isolation

- Build a deterministic local multi-file torrent with boundary-aligned and boundary-crossing file layouts.
- Add the same immutable `torrent_info` simultaneously to separate libtorrent sessions with unique save paths. Verify each session receives a distinct handle, distinct native storage/part-file, and independent file priorities.
- Drive two or more selected files concurrently (local seeder or deterministic injected pieces); assert both make download progress before either finishes.
- Verify boundary-partfile allocation stays within each child's root and reservation allowance, with no writes to sibling roots.
- Cancel/fail one child while another continues; prove one cleanup does not remove or pause the other's data.
- Verify session/handle removal is complete before root deletion and reservation release.

### Torrent progressive part readiness

- Use a small piece length and part size that force one storage part to cross multiple pieces and file boundaries.
- Deliver pieces out of order. Assert no part is scheduled until all pieces overlapping that part are complete/written; then assert it is scheduled without waiting for the full file.
- Assert exact bytes and exact part lengths, including final short pieces, v2/hybrid tail pieces, zero-length files, and file offsets not aligned to piece boundaries.
- Complete Discord parts out of order and verify byte counters, reference ordering, and final database commit.
- Verify the first part upload begins while later pieces are still downloading.

### Existing regressions

Retain and extend `tests/test_upload_manager.py`, `tests/test_torrent_metadata.py`, `tests/test_torrent_recovery.py`, and `tests/test_torrent_storage_safety.py`. The current CI workflow compiles backend/core/tests, runs Upload Manager and torrent metadata/recovery tests, and separately installs `libtorrent==2.1.3` for native storage-safety tests. Add the new multi-session and progressive-readiness cases to the native CI job.

## 7. Expected implementation files (later phases; not changed in Phase 0)

| File | Expected responsibility |
|---|---|
| `core/discord_storage.py` | Single authoritative global 48-part scheduler/gate, channel accounting, retry permit lifetime. |
| `core/transfers/progress.py` | Shared part scheduling helper, payload-memory bound, ready-part submission, ordered acknowledgement/progress semantics. |
| `core/torrent/tasks.py` | Isolated per-file native sessions, piece-aware part readiness, progressive concurrent upload, safe drain/cleanup. |
| `core/torrent/performance.py` | Consistent settings for per-file native sessions and resource controls, if needed. |
| `core/ingestion/queue.py` | Review per-user count cap/fairness; preserve byte-based admission and reservation growth. |
| `core/ingestion/groups.py` | Preserve independent child lifecycle and coordinate task progress/cancellation. |
| `core/ingestion/task_models.py` | Only if shared task progress/cancellation metadata needs a compatible extension. |
| `tests/test_upload_concurrency.py` (new) | Global scheduler, fairness, retry, cancellation, out-of-order completion tests. |
| `tests/test_torrent_storage_safety.py` | Multi-session same-info-hash isolation, boundary storage, cleanup regression. |
| `tests/test_torrent_progressive_upload.py` (new) | Piece readiness, early upload, out-of-order pieces and references. |
| `.github/workflows/regression-tests.yml` | Run the new upload and native torrent regression suites in CI. |
| `README.md`, `AGENTS.md` | Update concurrency and torrent behavior documentation after implementation is verified. |

## 8. Phase 0 boundary and validation

- Inspected `AGENTS.md`, the current README upload/torrent/Upload Manager sections, the requested transfer/storage/torrent/ingestion modules, repository-wide upload call sites, and existing upload/torrent tests.
- Consulted the official libtorrent Session, Torrent Handle, Add Torrent, and Alerts references for duplicate-handle behavior, file priorities, piece readiness, `have_piece()`, `read_piece()`, and asynchronous flush/priority alerts.
- No application source, test, configuration, or README behavior was changed in this phase.
- Tests were not executed: Phase 0 is a source/documentation audit, and this GitHub-only inspection path does not provide a repository runtime for executing the test suite. Existing CI coverage and required new tests are listed above.
- The isolated-session design is a candidate supported by libtorrent's per-session duplicate rule, but **concurrent same-info-hash isolation is not yet proven by this repository's tests**. Do not remove `native_lock` until the new native regression passes on the pinned CI binding.


### Peer-aware piece selection and hash-failure recovery

Every piece intersecting the selected file is assigned equal normal priority (4), while unselected-file pieces remain at zero. Libtorrent's own peer-aware picker can then select whichever selected-file pieces are currently available from connected peers; file order is not used as a download sequence. Discord parts remain independently gated by have_piece() for every intersecting piece and are uploaded as soon as their bytes are verified and flushed. Upload completion is indexed by original part number, so final references are emitted in file order even when downloads and uploads complete out of order.

A hash_failed_alert is a normal rejected-peer-data event. Libtorrent discards the failed piece and can request it again; the reader invalidates only that piece's cached read/flush state, waits for it to become verified again, and retries its part upload. A matching file_error_alert remains a fatal native storage failure. The full selected-file staging reservation remains held until all native and upload workers drain, the handle/session are detached, and the complete task root is removed.
