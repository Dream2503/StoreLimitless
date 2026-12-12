# StoreLimitless Agent Instructions

> **Purpose:** Give every coding agent a reliable starting point for understanding, changing, testing, and documenting StoreLimitless.
>
> **Last reviewed:** 2026-12-10 against the repository's `main` branch.
>
> These instructions apply to the whole repository. Read this file before making changes. Then inspect the current source code and the relevant parts of `README.md`; this file is a map and a set of rules, not a substitute for investigating the implementation.

## 1. Non-negotiable working rules

1. **Understand before editing.** Do not start changing files based only on a user description, filename, old conversation, or assumption. Inspect the current implementation first.
2. **Trace the complete feature path.** Follow callers, callees, data structures, API contracts, persistence, background tasks, UI state, cancellation, and error handling that participate in the requested behavior. A feature can span the frontend, API, core transfer code, database, process-local state, Discord, and Android.
3. **Treat current code as the implementation source of truth.** Use tests, schemas, configuration, and runtime/build scripts to confirm behavior. Documentation can lag. When you find a mismatch, verify which behavior is current and update the documentation in the same task.
4. **Preserve unrelated work.** Inspect `git status` and the diff before editing. Do not discard, overwrite, stash, reset, clean, or reformat unrelated user changes. Never use destructive Git operations unless the user explicitly requests them.
5. **Keep changes focused and complete.** Prefer a small end-to-end implementation over a broad rewrite. Do not leave placeholder functions, fake success paths, commented-out alternatives, or TODOs in place of requested functionality.
6. **Preserve compatibility deliberately.** Before changing a database field, API payload, serialized process-local state value, persisted file format, URL, or frontend/backend contract, find every reader and writer and decide how existing data and clients remain compatible.
7. **Do not invent project facts.** If a path, command, feature, dependency, test, or behavior is uncertain, inspect it. Clearly distinguish verified facts from assumptions.
8. **Report validation honestly.** State exactly which checks were run and their results. Never say a build or test passed if it was not run. Explain environmental blockers such as missing local credentials or unavailable external services.
9. **Do not deploy or publish accidentally.** Some build modes deploy to Vercel and publish GitHub release assets. Do not run deployment or release-publishing workflows unless the user requested that outcome.
10. **Do not expose secrets.** Never print credentials, tokens, signed URLs, private configuration, or secret-bearing generated files in logs, responses, tests, commits, or documentation.
11. **Branch and write authorization.** This user has explicitly requested that repository changes be committed and pushed directly to `main` by default. Treat a request to implement or fix code as authorization to commit and push the requested changes to `main` without asking again. Never create, checkout, switch to, or push any feature, fix, development, temporary, or other branch. If the user explicitly says not to commit or push for a particular task, leave the changes uncommitted. Before editing and again before committing/pushing, verify that the target is `main`. Never force-push. If direct writes to `main` are blocked by repository permissions or branch protection, stop and report the blocker; do not work around it with another branch or a pull request.

## 1B. Performance and memory engineering evidence

For every significant performance or memory optimization, require a recorded baseline, representative workload and environment, measured bottleneck, proposed change, regression tests, comparable before/after measurements, and explicit trade-offs. Prefer existing project benchmarks and the existing shared admission architecture; do not add a second scheduler or infer a win from a synthetic-only microbenchmark.

Do not make speculative changes to concurrency, buffer sizes, cache policy, executors, garbage-collection frequency, disk staging, or background-work lifecycles. Preserve streaming and safe concurrency. Every benchmark must identify its scope: synthetic versus live integration, target host, runtime, workload, and whether it includes external services/native children.

Keep memory concepts distinct:
- Process RSS/PSS/anonymous resident pages and system/cgroup availability are observed OS-level measurements.
- `tracemalloc` observes Python-traced allocations only; it does not attribute native library or subprocess allocations.
- Resource Manager reservation estimates are admission/accounting signals, not actual process memory measurements. Preserve estimated and observed reservation fields separately; never claim a process memory ceiling from the reservation total.
- When a subsystem cannot report exact native allocation, say so and use conservative estimates without presenting them as measured bytes.

Every acquisition must be cancellation-safe and every owner must drain/close/reap its resource before releasing the corresponding reservation. Cleanup should be idempotent where appropriate; never release a reservation while a payload, worker, writer, subprocess or native session still owns the resource.

## 1A. Strict implementation constraints

These constraints are mandatory for all implementation work. They supplement the project invariants below and take precedence over assumptions or convenience.

1. Inspect the current implementation and all relevant callers before editing.
2. Verify filenames, schemas, database identifiers, route definitions, and API contracts from source; never infer them.
3. Preserve existing application functionality and user data.
4. Avoid replacing established business logic or subsystems unless the requested behavior requires it.
5. Never introduce Redis, Redis-compatible services, Redis-shaped adapters, or Redis dependencies.
6. Do not add obsolete compatibility code. Remove a compatibility path only after tracing its readers/writers and confirming that persisted user data and supported clients no longer depend on it; retain necessary one-time data migrations until that is proven.
7. Do not use SQLite as a substitute for Redis or as persistence for transient backend job/session state.
8. Do not create a new backend cache service for directory listings. The existing PostgreSQL-authoritative metadata/process-local state design and browser IndexedDB listing cache are distinct responsibilities.
9. Do not recursively prefetch the directory hierarchy. Load nested directory listings on demand.
10. Do not issue separate count queries during dashboard refresh; use the already-returned PostgreSQL-maintained counters.
11. Never update/increment directory counters in application code before a successful durable database mutation. PostgreSQL transactional triggers/functions own counter maintenance.
12. Make retries idempotent so one logical mutation cannot increment counters more than once. Use the existing transaction/idempotency mechanisms after inspecting their current contracts.
13. Preserve upload/download progress semantics, queue ordering, cancellation, cleanup, and reporting across all existing clients.
14. Preserve Android behavior, the embedded backend, WebView bridge, IndexedDB, and native transfer/media integrations.
15. Do not silently change an API request/response shape, status code, or error contract. Coordinate all consumers and explicitly document any authorized contract change.
16. Never weaken authentication, session validation, authorization, ownership checks, or private-link protections.
17. Scope every user-specific cache read, write, invalidation, and migration to the authenticated account. Never expose one account's cached data to another.
18. Do not deploy, publish releases, or apply destructive/production database migrations without explicit authorization. Local/disposable validation must be isolated from production.
19. This user has authorized direct commits and pushes to `main` by default for repository implementation requests. Do not ask for separate commit permission; honor an explicit request to leave changes uncommitted if one is given.
20. Remove actual dead Redis-related code, dependencies, configuration, scripts, and references. Distinguish incidental words such as “rediscover” or “redistribute” and Cloudflare migration metadata from Redis implementation; do not damage unrelated code or licenses.

When an existing implementation appears to conflict with one of these constraints, inspect the complete feature path and relevant persisted-data/API contracts first. Choose the smallest safe change that preserves the confirmed architecture and functionality. Do not guess, perform broad rewrites, or silently migrate production data.

## 2. Mandatory project-context workflow

For every non-trivial task, use this workflow:

### Before editing

1. Read this `AGENTS.md` and the relevant `README.md` sections.
2. Verify the current branch is `main`, inspect the working tree and recent relevant history, and preserve the user's current changes. Do not create or switch branches.
3. Search for the feature's entry points, definitions, imports, call sites, routes, models, serializers, frontend consumers, and tests.
4. Trace the request from the initiating UI/API/runtime entry point through all affected layers to its storage or external-service boundary and back.
5. Inspect adjacent error handling, concurrency, retries, cancellation, cleanup, resource ownership, and security checks. These are common sources of regressions.
6. Identify the intended behavior and compatibility constraints before choosing an implementation.

### While editing

1. Keep existing architecture and naming conventions unless the task requires a deliberate architectural change.
2. Change all affected layers together. Do not make the frontend expect a new response while leaving the backend contract unchanged, or vice versa.
3. Preserve asynchronous behavior correctly. Do not block the event loop with long synchronous I/O or CPU work; use the project's existing offloading/concurrency patterns where appropriate.
4. Treat upload/download progress, queue ordering, cancellation, partial files, retries, and final database commits as correctness requirements, not cosmetic details.
5. Avoid unnecessary dependencies and do not silently replace an existing subsystem with a different service or provider.
6. Add or update focused regression tests when they materially protect the requested behavior. Keep test changes alongside the implementation when the user authorizes committing them; otherwise keep them uncommitted. Never treat tests as passed unless they were actually executed.

### Before finishing

1. Review the complete diff, not just the files you remember editing.
2. Run the most relevant tests, lint checks, type checks, syntax checks, and/or builds that are practical.
3. Check that no secrets, generated files, caches, local configuration, build outputs, or unrelated edits were included.
4. Update this `AGENTS.md` in the same task as required by **Section 10**.
5. Verify the branch is still `main`, commit the intended changes on `main`, and push directly to `origin main` by default for this user. Do not ask for separate commit/push permission. Never create another branch or force-push. If pushing is blocked, stop and report it rather than changing the workflow.
6. Summarize the implementation, relevant files, validation performed, and anything not verified.

## 3. Product and architecture overview

The Vercel frontend is a separately built static app and does not receive backend `/config.js`. Its build supplies `VITE_API_URL=https://cdn.storelimitless.workers.dev`, which the frontend uses to discover the current random Cloudflare Quick Tunnel. The backend `HOST` selector supports only `LOCAL` and `CLOUD`.

StoreLimitless is a self-hosted, metadata-driven personal cloud-storage application. The tracked application combines:

- **Frontend:** React with Vite, located in `frontend/`.
- **Application API:** Python with FastAPI, located in `backend/server/`.
- **Core runtime and transfers:** Python service lifecycle, storage coordination, file transfer, streaming, external tools, and shared utilities in `core/`.
- **Database:** PostgreSQL for users, directory/file metadata, and ordered references to stored file chunks.
- **Coordination/cache:** process-local state for cached models and upload-job/session state.
- **Remote file bytes:** Discord attachments. **Discord is the sole remote storage backend.**
- **Global part uploads:** `Discord.MAX_PARALLEL_UPLOADS` configures one process-wide Discord part-send scheduler shared by every source. The default is 24, configurable up to 48 with `STORELIMITLESS_DISCORD_UPLOAD_CONCURRENCY`. All sources must submit ready parts through the shared fair scheduler; payload factories run only after a slot is assigned. Do not add per-file/source upload pools or bypass `Discord.upload()` / `Discord.upload_part()`.
- **Android:** A native Android shell/WebView plus Chaquopy Python runtime and the React frontend, under `android/`.
- **Stable deployment proxy:** Cloudflare CDN Worker under `backend/cloudflare/`.
- **Release/build orchestration:** Root `build.sh`, with implementation scripts under `scripts/internal/`.

The separate Python SDK repository is not part of this tracked application tree. Do not assume SDK source lives in this repository.

### Architecture boundaries

- The browser talks to the StoreLimitless HTTP API; it does not talk directly to Discord or PostgreSQL.
- `backend/server/` owns HTTP routes, authentication, validation, and API-facing operations.
- `backend/database/` owns database models, PostgreSQL connectivity/schema setup, process-local state integration, and database export utilities.
- `core/` owns application lifecycle, shared storage/transfer operations, Discord integration, streaming/byte-range reads, caching, progress, and supporting utilities.
- PostgreSQL stores metadata and ordered chunk references; Discord stores the file bytes.
- process-local state supports coordination and cached/job state. It is not the durable file-byte store.
- `backend/cloudflare/worker.mjs` implements discovery, public redirects and DAV forwarding.

### Important product invariants

- Keep Discord as the only remote storage provider. Do not reintroduce Telegram, Telethon, data-center abstractions, provider selectors, or legacy `data_center` fields unless the user explicitly changes this product decision.
- Preserve the relationship between virtual directories, file metadata, and ordered Discord chunk references. A file must be reconstructed in the original byte order.
- Keep user/account scoping and ownership checks intact for database queries, public links, file operations, and upload jobs.
- HTTP login sessions are positive PostgreSQL records in device_sessions, keyed by SHA-256 of the signed device credential and linked to the stable users.session_id UUID. No login TTL or startup epoch. Logout removes only the presented hash. Private stream/download/ZIP links require a live device session; never authorize using only the account UUID or absence of a revocation marker.
- Preserve the distinction between durable database state and transient process-local state/cache/job state. PostgreSQL is durable; all job/session/progress/queue/lock state is process-local and is discarded on backend restart.
- The backend must run as one process with exactly one Uvicorn worker and one active instance. Desktop and Android Uvicorn configurations explicitly set `workers=1`; FastAPI lifespan rejects spawned worker processes and any nonempty `WEB_CONCURRENCY` other than `1`. Never add multi-worker, Gunicorn multi-worker, container replica, or horizontal autoscaling settings while coordination remains in Python memory; FastAPI lifespan owns state-manager and scheduler startup/shutdown. Vercel is static frontend hosting and the Cloudflare Worker is a routing/registry layer, not an API/job-state deployment.
- Video/file streaming is based on reading stored source bytes with HTTP range/seek support. Android Media3 requests progressively stream the first required Discord range; complete-part cache and the legacy ordered path remain in place for non-Media3 clients. Do not introduce transcoding, remuxing, or a different media pipeline unless the task explicitly requires it. Inspect the current player and Android media implementation before changing media behavior.
- Browser-file batches and remote-import tasks have different flows. Inspect the current queue/session implementation rather than assuming they share the same lifecycle.

## 4. Repository map

Use this map to find likely entry points. Confirm current paths and responsibilities before editing; files may move over time.

| Path | Responsibility |
|---|---|
| `core/main.py` | Application startup/shutdown and coordination of API, frontend, process-local state, and storage services |
| `core/config.py` | Runtime paths and configuration constants |
| `core/storage.py` | Shared storage/database abstractions and access points |
| `core/utils/`, `core/runtime/`, `core/cache.py` | Shared utilities, process lifecycle and synchronized cache |
| `core/discord_storage.py` | Discord-backed file-part storage integration |
| `backend/server/app.py` | FastAPI application construction and middleware |
| `backend/server/routers/` | HTTP endpoints for accounts, files, uploads, public routes |
| `backend/server/services/` | API service and upload-job state |
| `core/ingestion/`, `core/torrent/`, `core/transfers/` | Remote import, torrent primitives, and transfer coordination |
| `backend/server/security.py`, `jwt_handler.py` | Password/public-token security and authentication token handling |
| `backend/database/connection.py` | PostgreSQL pool, schema initialization, and migrations |
| `backend/database/models/` | User, directory, and file persistence operations |
| `backend/database/state_store.py` | process-local state manager, metadata cache, and serialized job/session data |
| `backend/database/memory_state.py` | Python dictionary/collection storage, TTLs, transactions, and asyncio locks |
| `frontend/src/` | React application, routes, views, upload workflows, and player UI |
| `backend/cloudflare/` | CDN registry and DAV Workers |
| `android/app/` | Android app, WebView/native integration, Gradle and Chaquopy configuration |
| `android/app/src/main/java/com/storelimitless/mobile/NativeMedia3Controller.kt` | Embedded Media3 playback engine behind the existing React video UI |
| `android/app/src/main/java/com/storelimitless/mobile/YouTubeMediaMuxer.kt` | Native Android muxer for compatible separate YouTube AVC/AAC streams |
| `android/build_android.py` | Generates Android runtime configuration and invokes the Android release build |
| `scripts/internal/` | Internal desktop, Vercel, and Android build implementations |
| `scripts/tools/` | Developer integration and maintenance utilities |
| `scripts/benchmarks/` | Standalone performance benchmarks |
| `build.sh` | Public unified build/deploy/release entry point |
| `README.md` | User/developer documentation and detailed system behavior |

When investigating a feature, use repository-wide search to find all references rather than assuming the first matching file is the only implementation.

## 5. Data, storage, and transfer rules

### PostgreSQL and data model

- PostgreSQL is the durable source for accounts, virtual directories, file metadata, ownership, trash state, and the ordered references needed to reconstruct files.
- Inspect `backend/database/connection.py` and the relevant model module before changing schema or persistence behavior.
- Check both new-install schema creation and upgrade paths for existing databases.
- Prefer additive, repeatable, backward-compatible migrations. Do not drop or rewrite user data, remove columns, or change persistent formats without explicit user approval and a clear migration/rollback plan.
- Preserve transaction boundaries, uniqueness/ownership constraints, and consistency between file metadata and stored chunks.
- Use the project's existing database access patterns. Do not add ad-hoc connections or synchronous database work to async request paths without examining the established abstraction.

### Discord storage

- Discord is the sole remote byte-storage backend.
- Inspect the Discord integration and the upload/download helpers before changing chunk size, concurrency, attachment creation, link refresh, retries, or cleanup.
- Persist only ordered Discord channel/message references. Resolve the current attachment URL from the source message for each read, hold it only in request memory, and never store or cache it.
- Do not log or expose Discord tokens, message secrets, or private attachment links.
- Never assume a Discord API call is instantaneous or infallible. Preserve appropriate rate-limit handling, retry limits, and cancellation behavior.

### process-local state and job state

- Inspect the process-local `MemoryManager`, serialization/deserialization code, key naming, expiration behavior, and every producer/consumer before changing cached or job data.
- process-local state state may be transient. Do not make it the only copy of information required to recover durable files.
- **File chunk references:** PostgreSQL keeps display metadata in `public.files` and the ordered `TEXT[]` of durable `channel_id/message_id` references in the one-to-one `public.file_links` table. Never add chunk arrays back to `files`. Login, explicit refresh and listing queries read only `cardinality(file_links.links)` as `total_parts`; they must not fetch or deserialize the reference arrays. Listing models remain unloaded and carry a part count; never overwrite links from an unloaded model. Individual content operations hydrate the selected file on demand, with owner/version-scoped process-local state keys and expiry. File metadata plus reference-array inserts/replacements must commit atomically. Downloads resolve the latest attachment URL from the source Discord message for that request only; do not persist or cache temporary attachment URLs. Deleting a file cascades to its `file_links` row. The generic tree-record mapper accepts `total_parts` without hydrating source links. Normal startup skips schema DDL when direct pg_catalog row checks confirm the current schema. Do not use information_schema.columns or deparse defaults for the readiness probe; these may acquire application relation locks. Actual migrations retain bounded lock/statement waits. Desktop shutdown closes the PostgreSQL pool.
- **Directory/file metadata cache policy:** User.get() and warm tree/directory reads remain cache-only. Explicit password login or GET /auth/tree?refresh=true rebuilds the account cache; additionally, after successful durable device-session authorization, a missing account cache is rebuilt through single-flight recovery so restarts do not require a login. GET /auth/directory?directory=...&refresh=true is reserved for a first-visit IndexedDB cache miss and rebuilds the account metadata cache from PostgreSQL before returning that directory. Never recover metadata for an unauthenticated request. Ordinary navigation, reload, and upload completion must not rebuild a warm cache.
- **Immediate directory counters:** `public.directories.directory_count` and `file_count` count active immediate child directories and visible files only; they are never recursive, and `.clipboard.json` and `.__folder__` internal marker records are excluded. `public.users.home_directory_count` and `home_file_count` mirror the `/home` row. PostgreSQL triggers maintain these values in the same transaction as file/directory inserts, deletes, moves, trash, and restore transitions. Never increment counters in Python. Folder-tree path changes must use `storelimitless_move_directory_tree` so only the moved root's external parent counters change. Permanent subtree deletion must use `storelimitless_delete_directory_tree`. To repair drift, run `SELECT public.storelimitless_reconcile_directory_counts();`; it locks the metadata tables while rebuilding counts and Home mirrors. Apply the timestamped Supabase migration before deploying code that uses these columns/functions.
- Keep upload job/session state consistent across creation, progress updates, completion, failure, cancellation, and cleanup.
- LOCAL desktop and Android sidebar cache-clear actions may remove only reusable downloaded chunks under `Storage.CACHE_DIR` (`transfer/cached/`). Never clear backups, active per-job transfer staging, or upload/download session state as part of that action. Desktop and Android both use the same process-local Python state manager; temporary jobs and sessions are not persisted.
- The clipboard backend document remains authoritative. It supports legacy text/image/file records and composite `entry` records with an optional title, text content, and up to 20 attachments. Each attachment is independently validated and may be up to 10 MB inclusive; do not apply an aggregate 10 MB limit. `POST /auth/clipboard` creates entries and `PUT /auth/clipboard/{item_id}` replaces an entry while preserving its ID and creation timestamp. Keep legacy records readable. Website and Android WebView clients maintain an account-scoped persistent IndexedDB snapshot, sync it after login and after the explicit PostgreSQL force-refresh action, and update it after clipboard mutations.
- When changing a serialized structure, account for old values that may remain in process-local state until expiry or are read by another running version.

### Uploads, downloads, and streaming

- Trace the entire flow across browser/API, upload session, worker/queue, Discord chunk transfer, database finalization, process-local state progress, and frontend tray.
- Preserve correct ordering, per-file status, progress semantics, and cleanup of temporary/partial data.
- Review concurrency limits and memory/disk usage before increasing parallelism or buffering.
- Cancellation must be safe against in-flight work and database finalization. Do not leave a partial file record or orphaned temporary state.
- For remote imports, inspect the source-specific downloader and its integration with the common upload path.
- For streaming changes, inspect byte-range parsing, seeking, cache behavior, Discord reads, HTTP response headers, browser player behavior, and Android playback separately. Do not infer Android behavior from desktop browser behavior.
- For HTTP directory imports, inspect `core/ingestion/http_directory.py`, `core/ingestion/browser.py`, the Playwright startup check in `core/main.py`, and `storelimitless-backend.spec`. PyInstaller must collect the Playwright Python package and its bundled Node driver; Chromium itself is verified/downloaded into the target user's persistent cache by a dedicated startup background worker, not on the server readiness path. On Linux, dependency validation must inspect both the full Chromium executable and the separate `chromium_headless_shell` executable that headless launches use. If launch validation fails despite a clean `ldd` check, rerun the idempotent Chromium installer to repair a partial/missing headless-shell download, rerun Playwright's host dependency installer once, and perform a fresh headless launch check. Keep this setup optional to ordinary API startup, but surface detailed failure diagnostics and retry it when an HTTP directory is imported.
- A UI progress change is not complete unless the underlying API/job state supports it reliably.

## 6. Frontend and API contract rules

- The frontend is React/Vite. Check `frontend/package.json`, the lockfile, Vite configuration, and current route/component structure before changing tooling or dependencies.
- Keep API request/response shapes, authentication headers, error semantics, and frontend types/assumptions aligned.
- Inspect all API consumers before changing a route or payload. Search for route strings and field names across the repository.
- Preserve account scoping, loading/empty/error states, keyboard/touch behavior, and responsive layouts when modifying dashboard or upload UI.
- In `DashboardWorkspace.jsx`, the desktop file-table header and file rows must use the same CSS grid column template in the same order. When adding, removing, or resizing a column, update both templates together; otherwise headings drift away from their row values.
- Avoid duplicating backend business rules in the browser. The server remains responsible for authorization, validation, and durable mutations.
- If a change affects the public/stable proxy path, inspect `backend/cloudflare/worker.mjs` and the FastAPI/tunnel registration and discovery flow.
- Avoid exposing internal service credentials or private upstream URLs in browser bundles or client-visible logs.

- Directory browsing uses the frontend IndexedDB service layer under `frontend/src/services/directoryCache/`. Database version 4 stores directory metadata and immediate child-folder references in `directories`, individual file records in `files`, and indexes both stores by account plus directory/path. The v2 account-wide `directory-trees` snapshot is retained only as a read-once compatibility source; successful writes migrate it to the indexed layout. Cache identity is derived from the authenticated JWT subject (or the full custom session token), and cache writes replace only that account's rows atomically. PostgreSQL remains authoritative; failed requests must not overwrite a valid cache with an empty listing. The legacy adapter is `frontend/src/pages/dashboard/directoryCache.js`, and clipboard shares the same IndexedDB database opener/version. Skeleton count snapshots use sessionStorage keys `storelimitless:counts:<account>:<directory_id>` with a separate account-scoped path-to-directory-ID index so cached counts can be read synchronously before fresh listings return. Store only `directory_count` and `file_count`; refreshes never issue a separate count query. Successful create/copy/upload operations refresh their destination; rename, move, trash, restore, and permanent-delete flows reconcile affected directory listings and transactional counts from the server before the next cache snapshot is committed.

## 7. Android-specific rules

- Android uses the existing bundled React frontend. At startup `BackendSelection.kt` discovers and probes the registered hosted HTTPS tunnel first, using the embedded Chaquopy backend directly on failure (or to preserve active local transfers), without opening a Colab notebook or waiting for it to start. Remote WebView serves only APK-owned frontend assets under the established hosted frontend origin; do not expose runtime credentials or load remote HTML with native bridges. Native downloads, Media3 and cache operations use the selected backend; keep mode-specific session tokens and do not switch an active transfer between backends. The Gradle configuration is under `android/app/`.
- Inspect the Kotlin/Java activity/WebView bridge, Python runtime entry point, Gradle configuration, Chaquopy source/dependency configuration, and frontend asset preparation before changing Android behavior.
- Keep Android-compatible Python dependencies in `requirements-mobile.txt` and verify that pinned packages and wheels are supported by the configured Chaquopy/Python version.
- The current Android build configuration uses Python 3.12, JDK 17, Gradle 8.13, Android SDK platform 36/build-tools 36.0.0, and Node.js 22.13 or newer. Confirm the scripts before changing these versions.
- The build prepares a generated Python source tree and generated runtime assets. Do not commit generated build output.
- `android/build_android.py` reads literal assignments from the **local-only** `core/utils/env.py` using Python AST parsing; it does not execute that file. Dynamic expressions such as `os.environ.get(...)` are not extracted by that parser.
- The Android build places configuration values into `assets/runtime/mobile-env.json`. In particular, secrets copied from `env.py` are extractable from the APK. Treat such APKs as credential-bearing private artifacts. Do not publish or share them publicly without first redesigning secret handling so server secrets are not embedded in the client.
- Preserve the APK's required runtime assets and certificate checks unless the task deliberately changes the Android configuration flow.
- **Android OTA updates:** `android/build_android.py` embeds `buildTimestampUtc` in `assets/runtime/build-info.json`. `AppUpdater.kt` decides whether a GitHub APK is newer only by comparing that embedded UTC timestamp against the installed APK timestamp. Do not use APK hashes or runtime fingerprints to decide update availability; SHA-256 remains download-integrity verification only. Keep the package-name, signing-certificate and increasing `versionCode` checks because Android requires them for installation. Legacy installed APKs without the timestamp use Android's package update time as a conservative fallback.
- **Android video playback uses the existing React player UI.** Keep `frontend/src/pages/dashboard/components/ViewFile.jsx` as the source of its visible controls and styling. Do not reintroduce a standalone native player Activity or a separate native controller interface. The embedded Media3 player uses streaming-specific low-buffer settings, records DataSource byte/range counters and first-frame timing, and reports a first-frame snapshot to the signed stream endpoint. Matroska cue-seek suppression remains a disabled diagnostic-only flag to preserve ordinary seeking.
- `android/app/src/main/java/com/storelimitless/mobile/NativeMedia3Controller.kt` is the Media3 playback/demuxing engine only. It renders a native `TextureView` behind the transparent WebView player surface. The existing React controls drive play/pause, seek, volume, speed, fullscreen, and track selection through `MainActivity.NativeTransfersBridge`. React owns the user's persistent playback-speed preference; do not overwrite it from Media3's state ticker while a temporary long-press/spacebar 2× speed is active. The controller must republish state and track lists when the UI reconnects to an already-open stream, and keep the display awake only while playback is active.
- When changing this integration, keep the native surface aligned to the React player bounds, including WebView/system-bar insets, resizing, scrolling, and fullscreen transitions. Android Back should exit native fullscreen before navigating away.
- Track menus must enumerate every track Media3 exposes from the source, not just formats where `Tracks.Group.isTrackSupported(index)` is true. Show unsupported tracks as present but unavailable; never silently omit them from counts. Only allow selection for supported formats. Do not claim a track exists if the extractor did not report it.
- Audio languages are derived from each track's format metadata. Preserve both the language code and descriptive label so alternate tracks such as English and Hindi remain distinguishable. If a user reports a missing track, inspect the Media3 track-discovery logs and, when possible, the source file before assuming the device can select it.
- The React audio and subtitle selectors remain visible on every video and enumerate all tracks exposed by Media3, the browser media-element track API, or the Matroska source scan, including unsupported entries with an explicit availability status and reason. Only supported/selectable tracks may be chosen. The Video selector is only useful when more than one video track is discovered; subtitle selection must include an Off option. After Shaka error 4032, preserve the independent Matroska inventory when the native HTML video fallback emits later metadata/track events. Browser PGS/VobSub bitmap subtitle entries are listed as unavailable; Android Media3 handles bitmap subtitle rendering natively when supported.
- Media3 subtitle text cues are forwarded to the existing React player overlay. Bitmap subtitles and advanced subtitle styling may need separate support; do not claim full support without testing actual files.

## 8. Local configuration and secret handling

**`core/utils/env.py` is intentionally local-only. It is not tracked by Git.**

- `.gitignore` ignores `core/utils/env.py`. Preserve that rule.
- The developer's local checkout is expected to contain a valid `core/utils/env.py` with the required assignments. Its absence from GitHub is intentional, not permission to remove imports.
- Keep existing imports such as `from core.utils.env import DATABASE_URL` intact unless the user explicitly requests a configuration redesign.
- Never create, commit, push, overwrite, or generate a replacement `core/utils/env.py`, even as a template, unless the user explicitly changes this policy.
- Never invent credentials or ask an agent to infer them. Do not copy the file's contents into source code, docs, tests, logs, issue comments, or commits.
- Normal Python imports require the local file to exist. Git ignore does not make a missing Python module magically importable.
- The Android build script parses selected literal values from the local file and bundles some of them into the APK. This makes the APK sensitive even though `env.py` itself is not committed.
- Before running a build that requires local configuration, check only whether the expected file exists and whether the required keys are present; do not print the values.
- Other generated credentials, `.env` files, tokens, session files, and private certificates must also remain out of commits.

## 9. Build, test, and validation guide

Inspect each script before running it. Commands and dependencies can change.

### Frontend

From `frontend/`:

```bash
npm install --prefer-offline --no-audit --no-fund
npm run lint
npm run build
```

### Cloudflare Worker

Run `node --check backend/cloudflare/worker.mjs` and disposable routing checks before deployment. Do not commit test files.

### Python and shell checks

Focused Python unit tests live under `tests/` and can be run with `python -m unittest discover -s tests`. Also validate relevant non-publishing syntax, lint, compile and manual smoke checks before release. Use a disposable environment for manual checks involving uploads, account mutations or external providers. No automated GitHub Actions release gate is configured.

Run focused checks for the files changed. Common syntax checks include:

```bash
python -m compileall core backend
bash -n build.sh scripts/internal/*.sh
```

Compilation checks syntax only; they do not prove imports, external services, database operations, or runtime behavior work. Local-only configuration and optional native dependencies can affect runtime checks.

### Android

The normal public entry point is:

```bash
./build.sh android
```

This requires the local-only environment file and the Android toolchain/configuration described in Section 7. The internal Android builder can install/download build tools and SDK packages. Do not run it merely as a quick syntax check.

### Unified release builder

The root `build.sh` is not a harmless compile shortcut:

| Command | Current documented effect |
|---|---|
| `./build.sh` | Builds Linux/Windows LOCAL and CLOUD desktop executables, deploys the Vercel frontend, builds Android, and builds all five local release artifacts |
| `./build.sh false` or `./build.sh all false` | Runs the complete `all` build, but sets `BUILD_PUBLISH=0`; all five artifacts stay local and no GitHub release is created or updated. The separate Vercel deployment still runs. |
| `./build.sh frontend` | Deploys the Vercel frontend, builds Android, and replaces only the APK release asset |
| `./build.sh backend` | Builds the four desktop executables, builds Android, and produces release artifacts without deploying Vercel |
| `./build.sh android` | Builds Android and replaces only the APK release asset |

Normal invocations preserve reusable build files and caches: do not add `gradle clean`, remove release directories, clear PyInstaller work/dist directories, delete SDK binary versions, or prune unrelated GitHub release attachments. Desktop executables are reused when source, frontend (for LOCAL), toolchain, and installed-package fingerprints match. Tool archives are reused when already cached; dependency managers update existing environments in place. Desktop executables, frontend outputs, and Android APKs use input fingerprints or Gradle's up-to-date checks to skip unchanged work. Android versionCode advances only when APK inputs change. Do not add destructive cleanup of build/cache paths unless the user explicitly requests a clean rebuild.

These modes can access external services, install missing tools, deploy, update named GitHub release assets, or publish credential-bearing APKs. Run only the mode explicitly required by the user. Prefer isolated lint/syntax checks for ordinary code changes.

## 10. Documentation is part of every implementation

**Every task that changes application code must also review and update this `AGENTS.md` in the same task. Do not defer this to a future request.**

This applies to:
- New features and feature removals.
- Bug fixes and behavior changes.
- API, database, process-local state, storage, upload, download, streaming, or authentication changes.
- Frontend routes, components, interactions, and user-visible behavior.
- Android/native/runtime/build/deployment/configuration changes.
- Refactors or file moves that change where an agent should look or how a subsystem works.

Required maintenance procedure:

1. Re-check the relevant sections against the actual code after implementation.
2. Update architecture, file maps, invariants, workflows, commands, configuration requirements, and known constraints wherever the change affects them.
3. If the implementation changes code but does not change any standing instruction or architecture description, still add a concise entry to **Recent implementation notes** so this file is updated in the same task.
4. Keep those notes useful and compact. Retain the latest 10 entries; consolidate or remove older entries when their information is already represented in the current guide.
5. Do not document speculative behavior or claim a feature exists until it is implemented and verified.
6. If the task cannot update this file, explain the specific blocker in the final report. Do not claim that documentation was updated when it was not.

### Recent implementation notes
- **2026-12-13:** The root `./test.sh` runs Python `unittest` discovery and every Node.js `*.test.mjs` / `*.spec.mjs` suite under `tests/`; it fails fast, reports missing runtimes, and does not install dependencies or activate a virtual environment.
- **2026-12-12:** Transfer throughput tuning raises the default shared Discord send scheduler to 24 (bounded/configurable to 48 by `STORELIMITLESS_DISCORD_UPLOAD_CONCURRENCY`), raises the multi-account soft active-file fairness ceiling to 16 (bounded/configurable to 32 by `STORELIMITLESS_MAX_ACTIVE_PER_USER`), and increases isolated libtorrent `parallel_file` peer/request depth. Disk leases and Resource Manager admission remain authoritative; actual VM throughput, Discord 429 behavior, native memory and disk headroom must be measured before raising these limits further.
- **2026-12-12:** Torrent tray rows distinguish zero acknowledged bytes from an active submitted upload: when the backend marks `upload_active` and no part acknowledgement has arrived, the upload bar animates and explicitly says confirmation is pending. Confirmed byte counts and measured rates remain unchanged; the UI does not invent in-flight byte or speed estimates.
- **2026-12-12:** The shared Discord scheduler now separates Resource Manager admission waiters from active send slots. Jobs blocked waiting for payload RAM no longer consume/report a network slot; bounded admission and send counts still share the same process-wide limit. The opt-in memory profiler reports waiting upload admissions separately, with regression coverage for admission blocking and cancellation cleanup.
- **2026-12-12:** Progressive torrent parts now use libtorrent's asynchronous `read_piece()` / `read_piece_alert` path directly after hash-verified piece readiness; they no longer call `flush_cache()` for every ready batch. A cache flush is a torrent-wide disk barrier that closes file handles, so it remains only at final native-handle shutdown before the staged file is verified. The session factory still enables storage/error/status alerts before handle creation. Regression coverage proves progressive reads complete without a cache-flush alert; native final-flush/storage-safety coverage remains separate.
- **2026-12-12:** Resource Manager admission applies ELEVATED/HIGH priority gates without waiving the minimum available-memory floor, global reservation budget, or process RSS ceiling. CRITICAL rejects new work except high-priority continuations that preserve the dedicated continuation headroom. ProcessMemory expiry sweeping snapshots only a bounded batch before deleting entries. Test-only `core.utils.env` and database-connection module patches are scoped or restored so test collection order cannot leak fake configuration into unrelated modules.
- **2026-12-12:** Frontend UUID creation routes folder-creation idempotency keys and local upload-failure job IDs through the shared `createUniqueId()` helper. It prefers `crypto.randomUUID()`, falls back to `crypto.getRandomValues()` for insecure LAN HTTP contexts, and retains its last-resort fallback for browsers without Web Crypto.
- **2026-12-12:** Part 6 requires evidence before significant performance changes. The memory-soak harness no longer retains task IDs across completed batches; it labels Resource Manager reservation bytes as estimated admission accounting, separate from measured RSS/PSS/anonymous memory and Python-only tracemalloc. `--compare-to` provides a workload/runtime-matched, non-gating before/after comparison. Synthetic CI does not establish target-VM or native-subprocess behavior; significant changes require a documented baseline, bottleneck, regression tests, comparable memory and latency/throughput data, and trade-offs.
- **2026-12-12:** Phase 12 adds a repeatable bounded memory-soak harness and a production-limit multi-producer scheduler stress regression. The harness samples RSS/PSS/anonymous memory, optional tracemalloc, available memory, thread/async-task counts, Upload Manager active/retained task counts, cache index size, Discord slot/payload counters, Resource Manager reservation bytes/categories, and batch/task latency. It reports observations and deltas instead of enforcing a fabricated 512 MB cap. CI executes only synthetic smoke workloads; real Discord, public torrent, YouTube/HTTP, media, range-streaming and native-memory validation remain target-VM exercises.
- **2026-12-12:** Phase 10 bounds media work on low-memory hosts with one process-wide yt-dlp/FFmpeg/FFprobe/native Android mux admission semaphore (default 2, configurable 1–4 via `STORELIMITLESS_MEDIA_CONCURRENCY`) plus Resource Manager reservations. `core/runtime/media_process.py` drains subprocess stdout/stderr continuously, retains only a bounded 64 KiB diagnostic tail and a bounded 1 MiB FFprobe JSON prefix, starts isolated process groups, and terminates/reaps children on timeout or cancellation. Synchronous yt-dlp/metadata workers are shielded and drained before media slots and RAM reservations release because cancelling `to_thread()` does not stop its thread. Local/remote FFprobe uses the supervisor; local metadata probing does not use `capture_output=True`. File-backed media intermediates, desktop output/merge formats, Android AVC/AAC native sample muxing, and the playlist worker limit remain unchanged. Limits and estimates require target-VM RSS/throughput validation; native child memory is not measured exactly by Python RSS.
- **2026-12-12:** Phase 9 introduces a single reusable bounded executor for finite blocking I/O (configurable 2–16 workers, default 6), initialized/closed by ASGI lifespan on desktop and Android. Scalar active/pending/completed/failed/thread counters are exposed in the opt-in memory profiler. Long-lived synchronous HTTP stream iterator reads remain on asyncio's default executor so they cannot starve filesystem/database I/O; Discord's event-loop thread, libtorrent native disk/AIO threads, and FFmpeg subprocesses retain their own lifecycles. Do not claim a production thread-count reduction without target-host measurements; tune worker count only after representative workload benchmarks.

- **2026-12-12:** Phase 8 bounds cache-index restoration by disk-cache bytes, retains the newest eligible entries, never reads payload files, and counts cache-clear files incrementally. ProcessMemory expiry sweeping is batch-bounded; keyed locks are reference-counted for holders and waiters instead of inspecting asyncio internals. Only upload activity diagnostics gain a one-hour TTL; durable account cache and active upload job/session/ownership state remain non-expiring and explicitly lifecycle-managed. Partial chunk progress keeps its existing one-hour TTL and terminal outcomes retain their existing 24-hour TTL. Cleanup remains singleton and cancellation-safe. PostgreSQL remains authoritative for durable metadata.

- **2026-12-12:** Phase 7 ingestion memory follow-up incrementally decodes HTTP directory HTML while enforcing the existing 4 MiB raw-byte cap, retains only relevant anchor attributes, and scans Android's separate YouTube MP4/M4A outputs once. It preserves selection, the 200-page/1,000-file limits, the two-worker playlist cap, HTTP range and size correction, Google Drive's GuardedWriter and Upload Manager reservations, browser request-stream ingress, account ownership and backup/restore formats. FFprobe keeps its bounded loopback/range pipeline. Production RSS and throughput impact still require target-host measurements.

- **2026-12-12:** Phase 6 progress reporting uses explicit public-field serialization instead of recursive `dataclasses.asdict()` copies. UploadManager retains versioned serialized task/parent records and invalidates on progress, lifecycle transitions, parent aggregate finalization, retry, corrected-size enqueue, plus dynamic queue-position/reservation changes at snapshot time. Returned response records have fresh top-level dictionaries, current positions and reservation bytes; account filters run before serialization. Existing parent aggregates remain incremental and torrent refresh does not re-project unchanged children. Cancelled tasks remain visible while worker/native cleanup and active leases drain; terminal history is retained rather than age-pruned because tray history and dismissal are UI-visible. `GET /auth/upload-batches` retains its existing `batches` and `queue_snapshot` schema; frontend tray fields are unchanged. Regression coverage verifies cache reuse/invalidation, parent-child progress, retry, queue ranks, and username isolation.

- **2026-12-12:** Phase 5 torrent/native memory optimization keeps independent per-file libtorrent sessions and the Upload Manager's byte-based disk admission; it adds no torrent-file semaphore, per-torrent upload pool, sequential piece window, or upload-acknowledgement-driven piece selection. The parallel_file profile remains 12 peers, 4 connection attempts/boost, a 2-second request queue, 32 outstanding requests, a 4-entry file pool, and one AIO/hash thread per session. STORELIMITLESS_TORRENT_ALERT_QUEUE_SIZE defaults to 1000 (clamped 64–10,000) and is applied only when the installed binding exposes the setting. Disk-cache size/expiry and outstanding disk-I/O defaults remain unchanged until target-VM throughput, CPU, disk activity, and RSS measurements justify tuning. TorrentPieceReader retains at most one recent full piece per reader, drains/invalidates pending futures on close, clears its cache, and drops native handle/session references. Progressive part tasks drain before reader close; verified 10 MiB parts use one backing bytearray exported as a read-only memoryview, while the shared Discord scheduler owns the view and releases the slot/reservation before a retry. The Discord file wrapper creates an independent memoryview for each attempt and closes it without invalidating the scheduler source. Only legacy upload() adapters convert the view to immutable bytes. Terminal storage failures remain terminal; typed native piece-read/transport failures retry the same original part index after scheduler cleanup. Native alerts and task-local session/handle references are released before RAM reservation release; the Upload Manager disk lease remains held through staging-root removal. Native storage-safety, random/non-adjacent readiness, out-of-order progressive upload, retry, cancellation, multi-file sibling-isolation, and cleanup regressions cover these contracts.

- **2026-12-12:** Phase 4 reduces complete Discord attachment downloads to one bounded mutable accumulator plus the returned immutable bytes object; it validates expected lengths before and after receipt and rejects empty, short, and overlong payloads. Clipboard JSON reconstruction no longer retains a list of complete attachment parts before joining; it uses the Resource Manager reservation and one byte accumulator, then decodes the one required JSON document. Range streaming remains progressive and uses the existing 512 KiB continuation reservation.

- **2026-12-12:** Phase 3 avoids copying each complete Discord part into a second `BytesIO` allocation. `core/discord_storage.py` uses a seekable/readable `IOBase` adapter backed by the original immutable `bytes`, matching discord.py's `File` contract. A fresh single-use `discord.File` wrapper is created for each outer retry, then closed in `finally`; discord.py retains its own internal retry/reset behavior. The global production scheduler remains at 8, and still reserves RAM before the lazy payload factory. The scheduler drops its worker payload reference before releasing that reservation. Do not claim true zero-copy multipart transport: aiohttp may still create bounded/request-body buffers, and each file-like `read()` returns the bytes slice required by the library.

- **2026-12-12:** Phase 2 audit fixes preserve a reservation's `continuation` policy during `grow()`. Without this, an already-admitted Discord send could pass initial admission under CRITICAL pressure but be blocked when its payload estimate grows. The `ResourceManagerConfig` now rejects an emergency headroom below 200 MiB, minimum availability below 64 MiB, continuation headroom below 32 MiB, non-positive limits, and misordered pressure thresholds. Keep the 512 MiB default budget and 256 MiB emergency floor as starting points for 1 GiB hosts; do not increase them without measuring system/cgroup availability and process RSS.

- **2026-12-12:** Phase 2 centralizes RAM admission in `core/resources/manager.py`, independent from Upload Manager disk leases and Discord's global part scheduler. The manager tracks estimates/observations, category, operation ID, priority, timestamps, waiting/reserved/released/cancelled state, growth, bounded condition-based waiters, pressure and snapshots. It uses fresh system/cgroup availability plus backend RSS and only subtracts reservation bytes not yet observed; it never treats RSS minus reservations as available RAM. Linux uses `/proc`/cgroup, Windows uses Win32 system/working-set APIs, and optional `psutil` is a fallback. Missing usable headroom and RSS measurements fails closed.
- Production reservation paths: diskless streaming upload (retaining its `MemoryByteBudget`); Discord's shared part scheduler (reserve `Discord.MAX_SIZE` only after one of its 8 global slots is assigned and before its lazy payload factory); full/ranged Discord attachment reads; direct HTTP/Google Drive staging-download buffers; YouTube media processing; YouTube size/playlist metadata; ffprobe/description metadata; and each isolated libtorrent file session. Session and source buffer values are admission estimates, not native allocator measurements. The `STORELIMITLESS_TORRENT_SESSION_MEMORY_MIB` default is 32 MiB per active selected-file session. Source streaming uses a 2 MiB buffer estimate and does not reserve RAM based on the complete file size.
- Pressure policy: ELEVATED defers priority below 40; HIGH admits priority 80 or above; CRITICAL blocks new reservations. Only a high-priority continuation belonging to an already-assigned Discord send slot or admitted ranged stream may continue through CRITICAL, and only while the configured `STORELIMITLESS_MEMORY_CONTINUATION_MIN_MIB` headroom remains and the process RSS ceiling is respected. Existing reservations are never revoked. For operations requiring both resource classes, acquire the Upload Manager disk lease first, then RAM immediately before allocation; never request disk while holding RAM. Release a torrent RAM reservation only after its native session has detached; keep its disk reservation through staging-root cleanup. FastAPI starts and closes the Resource Manager after transfer workers have drained.

- **2026-12-12:** Phase 4 compatibility follow-up uses an optional response `content_length` lookup for attachment reads. When neither the caller nor the response supplies a length, the adapter still rejects an empty body and returns the actual streamed bytes; it does not invent a length or concatenate retained chunks.
