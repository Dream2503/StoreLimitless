# StoreLimitless Agent Instructions

> **Purpose:** Give every coding agent a reliable starting point for understanding, changing, testing, and documenting StoreLimitless.
>
> **Last reviewed:** 2026-12-30 against the repository's `main` branch.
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
10. Do not issue separate count queries during dashboard refresh. Directory file/folder counts live in each directory ZIP manifest and are loaded on directory open; the browser may persist those derived counts locally for skeleton sizing.
11. Do not reintroduce physical directory_count/file_count columns. The four account-level counts live together in public.users.statistics JSONB and are refreshed transactionally; directory counts belong in ZIP manifests, not directory rows.
12. Make retries idempotent so one logical mutation cannot publish duplicate archive references or leave a directory marked ready with stale previews.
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

StoreLimitless is a self-hosted, metadata-driven personal cloud-storage application. The tracked application combines:

- **Frontend:** React with Vite, located in `frontend/`.
- **Application API:** Python with FastAPI, located in `backend/server/`.
- **Core runtime and transfers:** Python service lifecycle, storage coordination, file transfer, streaming, external tools, and shared utilities in `core/`.
- **Database:** PostgreSQL for users, directory/file metadata, and ordered references to stored file chunks.
- **Coordination/cache:** process-local state for cached models and upload-job/session state.
- **Remote file bytes:** Discord attachments. **Discord is the sole remote storage backend.**
- **Global part uploads:** `Discord.MAX_PARALLEL_UPLOADS` is one process-wide 8-part limit. All sources must submit ready parts through the shared fair scheduler; payload factories run only after a slot is assigned. Do not add per-file/source upload pools or bypass `Discord.upload()` / `Discord.upload_part()`.
- **Android:** A native Android shell/WebView plus Chaquopy Python runtime and the React frontend, under `android/`.
- **CLOUD serving topology:** Caddy terminates TLS and proxies to one FastAPI process on `127.0.0.1:8001`; that process serves the static React frontend and API together. The optional installable Vercel site is a static web-app entry point only. Its frontend code sends every feature/API/upload/download/share/media request directly to the VM; Vercel does not proxy those requests. User-facing public share URLs always use the canonical `https://storelimitless.vercel.app` origin, while the frontend performs their data and media requests against the direct VM API origin. Cloudflare Worker code under `backend/cloudflare/` is legacy/manual tooling, not part of the live request path.
- **Release/build orchestration:** Root `build.sh`, with implementation scripts under `scripts/internal/`.

The separate Python SDK repository is not part of this tracked application tree. Do not assume SDK source lives in this repository.

### Architecture boundaries

- The browser talks to the StoreLimitless HTTP API; it does not talk directly to Discord or PostgreSQL.
- `backend/server/` owns HTTP routes, authentication, validation, and API-facing operations.
- `backend/database/` owns database models, PostgreSQL connectivity/schema setup, process-local state integration, and database export utilities.
- `core/` owns application lifecycle, shared storage/transfer operations, Discord integration, streaming/byte-range reads, caching, progress, and supporting utilities.
- PostgreSQL stores metadata and ordered chunk references; Discord stores the file bytes.
- process-local state supports coordination and cached/job state. It is not the durable file-byte store.
- `backend/cloudflare/worker.mjs` is legacy/manual Worker routing code. Normal CLOUD API, upload, share, download, and media requests must go directly to the VM origin. Vercel may serve the static installable frontend shell, but must not proxy any of those feature requests.

### Important product invariants

- Keep Discord as the only remote storage provider. Do not reintroduce Telegram, Telethon, data-center abstractions, provider selectors, or legacy `data_center` fields unless the user explicitly changes this product decision.
- Preserve the relationship between virtual directories, file metadata, and ordered Discord chunk references. A file must be reconstructed in the original byte order.
- Keep user/account scoping and ownership checks intact for database queries, public links, file operations, and upload jobs.
- HTTP login sessions are positive PostgreSQL records in device_sessions, keyed by SHA-256 of the signed device credential and linked to the stable users.session_id UUID. No login TTL or startup epoch. Logout removes only the presented hash. Private stream/download/ZIP links require a live device session; never authorize using only the account UUID or absence of a revocation marker.
- Preserve the distinction between durable database state and transient process-local state/cache/job state. PostgreSQL is durable; all job/session/progress/queue/lock state is process-local and is discarded on backend restart.
- The hosted CLOUD VM must run one FastAPI process with exactly one Uvicorn worker and one active instance. That process mounts the built React frontend alongside the API routes; Caddy only terminates TLS and reverse-proxies to loopback `127.0.0.1:8001`. Android connects directly to the VM. Browser feature/API, upload, share, download, and media requests must go directly to the VM's public HTTPS origin even when the static installable shell was opened from `storelimitless.vercel.app`; Vercel may serve the shell/assets but must not proxy these requests. User-visible/copyable public file and folder links must always use the canonical `https://storelimitless.vercel.app` origin, never the IP-based VM origin. `frontend/src/api.js` owns this distinction: `API_URL` is the VM backend origin, while `publicShareUrl()` builds human-facing links from the canonical website origin. Do not make public share URLs depend on the current page host or `API_URL`. Do not route backend traffic through Vercel or Cloudflare Workers or add a second frontend server. FastAPI lifespan rejects spawned worker processes and any nonempty `WEB_CONCURRENCY` other than `1`; preserve the single-process invariant because coordination state is held in Python memory. Android's WebView interceptor must serve only APK-owned static UI assets and let API/media paths such as `/auth`, `/public`, and `/health` fall through to the direct VM origin.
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
- **Directory preview archives and account statistics:** `public.directories.metadata` stores only archive-generation state and durable Discord message references. Each referenced ZIP contains a manifest with counts and per-file metadata/assets for that directory's immediate files only; child folders keep independent archive pointers. Never recurse into child folders while building a parent archive. `public.files.description` stores per-file derived metadata in JSONB; uploads and content replacements populate it from their already-staged local source before the insert/update commits. The four account counters live in `public.users.statistics` JSONB; PostgreSQL triggers recompute that object from active file/folder rows. Directory mutations invalidate the affected archive pointer, and successful archive replacement publishes new references atomically.
- Keep upload job/session state consistent across creation, progress updates, completion, failure, cancellation, and cleanup.
- LOCAL desktop and Android sidebar cache-clear actions may remove only reusable downloaded chunks under `Storage.CACHE_DIR` (`transfer/cached/`). Never clear backups, active per-job transfer staging, or upload/download session state as part of that action. Desktop and Android both use the same process-local Python state manager; temporary jobs and sessions are not persisted.
- The clipboard backend document remains authoritative. It supports legacy text/image/file records and composite `entry` records with an optional title, text content, and up to 20 attachments. Each attachment is independently validated and may be up to 10 MB inclusive; do not apply an aggregate 10 MB limit. `POST /auth/clipboard` creates entries and `PUT /auth/clipboard/{item_id}` replaces an entry while preserving its ID and creation timestamp. Keep legacy records readable. Do not initialize, download, or synchronize the clipboard during registration, login, app startup, page reload, or directory refresh. Create an empty clipboard document lazily on the first explicit clipboard GET/POST, and download its Discord-backed contents only from the authenticated GET endpoint or an explicit clipboard mutation. Website and Android WebView clients keep an account-scoped IndexedDB snapshot as an offline fallback and update it after clipboard mutations.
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
- If a change affects the public/stable proxy path, inspect `backend/cloudflare/worker.mjs`, `scripts/internal/deploy-cloudflare.py`, `scripts/internal/setup-vm-origin.sh`, and the VM Caddy origin flow.
- Avoid exposing internal service credentials or private upstream URLs in browser bundles or client-visible logs.

- Directory browsing uses the frontend IndexedDB service layer under `frontend/src/services/directoryCache/`. Database version 4 stores directory metadata and immediate child-folder references in `directories`, individual file records in `files`, and indexes both stores by account plus directory/path. The v2 account-wide `directory-trees` snapshot is retained only as a read-once compatibility source; successful writes migrate it to the indexed layout. Cache identity is derived from the authenticated JWT subject (or the full custom session token), and cache writes replace only that account's rows atomically. PostgreSQL remains authoritative; failed requests must not overwrite a valid cache with an empty listing. The legacy adapter is `frontend/src/pages/dashboard/directoryCache.js`, and clipboard shares the same IndexedDB database opener/version. Skeleton count snapshots use durable localStorage keys `storelimitless:counts:<account>:<directory_id>`; populate them from the directory ZIP manifest streamed when that directory is opened, not from removed PostgreSQL count columns.

## 7. Android-specific rules

- Android uses the existing APK-bundled React frontend. At startup `BackendSelection.kt` probes the direct VM HTTPS origin on port `8000` at `/health`; when healthy, WebView serves only APK-owned frontend assets under that VM origin and native API/download/ZIP/Media3 requests go directly to the VM. If the VM API is unavailable (or to preserve active local transfers), use the embedded Chaquopy backend on localhost. This is an API-process fallback only: the embedded backend still requires PostgreSQL to be reachable and files' bytes remain in Discord, so a full VM outage including PostgreSQL is not a true offline mode. Android uses the VM FastAPI HTTPS origin for all normal application traffic. Keep the single server-side `DATABASE_URL` on the VM only; never package PostgreSQL URLs, passwords, `SECRET_KEY`, or PostgreSQL CA material in the APK. Android embedded API mode is a process fallback only and still requires the VM database securely injected at runtime; it is not a standalone offline replica. Do not claim device-only account/file availability unless a local replica and sync system are implemented. Canonical `storelimitless.vercel.app` public share links must also be accepted as app links and converted to in-app paths; never load external HTML into the WebView with native bridges. When the user switches backend, cancel all nonterminal upload/import batches through the currently selected API before changing `BackendSelection`; abort active native file/ZIP downloads and close Media3 playback streams. Never migrate or replay an in-flight request on the new backend. Native downloads, Media3 and cache operations use the selected backend; keep mode-specific session tokens. The Gradle configuration is under `android/app/`.
- Inspect the Kotlin/Java activity/WebView bridge, Python runtime entry point, Gradle configuration, Chaquopy source/dependency configuration, and frontend asset preparation before changing Android behavior.
- Keep Android-compatible Python dependencies in `requirements-mobile.txt` and verify that pinned packages and wheels are supported by the configured Chaquopy/Python version.
- The current Android build configuration uses Python 3.12, JDK 17, Gradle 8.13, Android SDK platform 36/build-tools 36.0.0, and Node.js 22.13 or newer. Confirm the scripts before changing these versions.
- The build prepares a generated Python source tree and generated runtime assets. Do not commit generated build output.
- `android/build_android.py` reads literal assignments from the **local-only** `core/utils/env.py` using Python AST parsing; it does not execute that file. Dynamic expressions such as `os.environ.get(...)` are not extracted by that parser.
- The Android build places only non-database fallback settings into `assets/runtime/mobile-env.json`. Never include `DATABASE_URL`, `ANDROID_DATABASE_URL`, `SECRET_KEY`, or PostgreSQL CA files in an APK. The builder must inspect the completed APK and fail if these server-only values/assets are present.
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
- The Android build script parses literal values from the local file and bundles `DATABASE_URL`, `SECRET_KEY`, and the mobile runtime settings into the APK. The database URL and signing key are extractable from the APK, so treat every built APK as a private credential-bearing artifact even though `env.py` itself is not committed.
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

### Legacy Cloudflare Worker

The Worker under `backend/cloudflare/` is not in the normal CLOUD request path. Run `node --check backend/cloudflare/worker.mjs` only when deliberately changing this legacy/manual tooling; never require Worker deployment to validate or start the direct VM runtime.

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
| `./build.sh` | Builds Linux/Windows LOCAL and CLOUD desktop executables, builds Android, and builds all five local release artifacts; does not deploy Vercel |
| `./build.sh false` or `./build.sh all false` | Runs the complete `all` build, but sets `BUILD_PUBLISH=0`; all five artifacts stay local and no GitHub release is created or updated. No Vercel deployment runs. |
| `./build.sh frontend` | Legacy explicit Vercel frontend-only deployment; no APK or release assets are built |
| `./build.sh backend` | Builds the four desktop executables, builds Android, and produces release artifacts without deploying Vercel |
| `./build.sh android` | Builds Android and replaces only the APK release asset |

Normal invocations preserve reusable build files and caches: do not add `gradle clean`, remove release directories, clear PyInstaller work/dist directories, delete SDK binary versions, or prune unrelated GitHub release attachments. Desktop executables are reused when source, frontend, toolchain, and installed-package fingerprints match. Tool archives are reused when already cached; dependency managers update existing environments in place. Desktop executables, frontend outputs, and Android APKs use input fingerprints or Gradle's up-to-date checks to skip unchanged work. Android versionCode advances only when APK inputs change. Do not add destructive cleanup of build/cache paths unless the user explicitly requests a clean rebuild.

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

### Directory preview metadata architecture
- Directory backfill must classify files with the existing `core.directory_metadata._kind()` before resolving Discord links or downloading bytes. Files classified as `other` are skipped in both normal and `--retry` backfills; keep only a zero-byte staging marker and lightweight `kind: other` manifest record for accurate file counts and retry reconciliation.
- Directory preview archives are strictly non-recursive: each `directories.metadata` JSONB document points only to packages containing metadata/previews for files directly inside that directory. Child folders are represented as folders and hold their own metadata pointers. Never place descendants' files inside a parent's archive.
- PostgreSQL remains authoritative for directory/file existence, ownership, and relationships. Archive manifests are derived cache data and include statistics such as immediate file/directory counts. Login and full-tree refresh do not load or extract these preview packages; fetch them only when a directory is opened.
- Directory archive replacement must upload all new Discord parts through the existing fair `Discord.upload_part()` scheduler and atomically publish new durable message references in `directories.metadata`. Keep the old references until the replacement succeeds. Store Discord message references, never expiring CDN attachment URLs.
- Metadata streaming must authorize the current account and stream one file record at a time. Preview assets must be served through authenticated backend URLs/cache, not base64 payloads in the listing.
- `File.save()` is the shared post-insert trigger for automatic directory preview refreshes across browser uploads, links, copies, source imports, folders, playlists, and torrent completion. Queue work only after the database row and ordered Discord chunk references are durable; never run FFmpeg or archive generation inline in an upload worker. Coalesce saves per directory, debounce and throttle automatic refreshes, and run them as low-priority tickets through the global transfer queue so waiting user-facing transfers always go first. Keep the worker globally serialized with explicit recompute, keep `DIRECTORY_PREVIEW_SAMPLE_CONCURRENCY=1`, and use a queue-owned staging workspace that is removed before the next transfer starts. Publish per-file `preview_jobs` so the active dashboard can show pending work and refresh its previews. If another file is saved during a rebuild, preserve its processing job until a follow-up refresh includes it. Reconcile archive manifests against current direct-child file ID/name/type/size, reuse valid metadata/assets, and generate only missing or invalid entries. Unsupported `kind: other` payloads stay metadata-only and must not be downloaded. Preserve upload cancellation/progress semantics and keep archive replacement atomic. Manual recompute remains the explicit repair path; backfill runs directory by directory and handles immediate children only.
- Video preview montages for sources longer than nine seconds contain exactly nine validated one-second samples. Prefer scene changes near evenly distributed timeline anchors, with the anchor as fallback; preserve source timestamps/frame cadence using passthrough sample encoding and VFR montage assembly. Never force 24 FPS or a fixed frame count per sample: the resulting sample and montage frame counts follow the source. Probe each sample and final montage, require all nine samples and an approximately nine-second result, and never publish a partial montage. `--retry` must validate both the versioned sidecar contract and the actual archived MP4 duration/frame count; stale or invalid video records are discarded and recomputed. Keep source videos of nine seconds or less as one full-video preview; do not create a montage for them. Handle corrupt/no-video inputs gracefully and bound worker concurrency for low-memory hosts.

### Recent implementation notes
- **2026-12-30:** Android packages the one canonical `DATABASE_URL` and `SECRET_KEY` from the local-only `core/utils/env.py`. The shared URL must use a non-loopback PostgreSQL host reachable from the VM, build machine, and phone. The Android builder preflights PostgreSQL TLS and fails before Gradle if the URL points to localhost or is not reachable. Normal hosted requests still go directly to the VM API. The connection string is extractable from the APK, so keep the built APK private.
- **2026-12-30:** Android chooses the direct VM API when `/health` passes and otherwise starts the bundled Chaquopy API + React frontend on localhost. The fallback still depends on the configured PostgreSQL `DATABASE_URL` and Discord, so it does not survive loss of the VM-hosted database. Accept both VM and canonical `storelimitless.vercel.app` app links, then render routes using the selected APK-owned frontend origin.
- **2026-12-30:** Keep public share URLs (`/f/{share_id}` and `/s/{share_id}`) on the canonical `https://storelimitless.vercel.app` website origin regardless of whether the app is currently open from the VM or Vercel. Use `publicShareUrl()` for generated and copied public links. Keep `API_URL` separate and point all share data, file downloads, media streams, and authenticated feature requests directly to the VM.
- **2026-12-27:** Upload completion never starts directory preview generation. Preview metadata is produced only after the user explicitly requests directory recomputation; the rebuild reuses valid existing file records/assets, increments processed/skipped progress for reused files, and generates previews only for new or invalid entries.
- **2026-12-30:** New durable file inserts queue low-priority automatic preview refreshes through the global transfer queue. Coalesce files per directory, prioritize waiting user transfers, reuse matching archive assets, and preserve pending file jobs across overlapping generations.
- **2026-12-27:** Desktop browser video routing prefers native HTML5 byte-range playback for MP4/M4V/WebM/OGV/OGG/MOV. If the native media element reports a network/decode error, try Movi once and preserve the current playhead; if Movi fails, return to native playback without looping. Keep MKV on its dedicated Shaka path and Android Media3 unchanged.
- **2026-12-27:** Clipboard documents are loaded from Discord only after the authenticated Clipboard page is opened or a user-initiated mutation needs the existing document. Do not sync on login, startup, reload, or directory refresh. New accounts create the hidden document lazily on first clipboard use; the first open returns an empty list without re-downloading the just-created file.
- **2026-12-27:** The video player's metadata effect must be declared after `syncVideoLayout`; its dependency array evaluates during render, so referencing the later `const` callback earlier throws a temporal-dead-zone `ReferenceError` before the video element can mount.
- **2026-12-27:** Dashboard list-table Description headers, values, and loading placeholders are left-aligned with the other metadata columns in both the main file list and Favorites, preventing the Description column from visually crowding Size.
- **2026-12-27:** File descriptions are calculated from completed local staging sources before file insert/update commits. Backfill and ingestion finalizers share `core.file_description`; copies preserve source JSONB descriptions and unsupported types remain NULL without duplicate downloads.
- **2026-12-27:** File-description backfill treats .bat, .cmd, .inf, .md5, and .cue as text sidecars and uses the existing line-count/average-line-length description shape. Keep installer payloads and generic archives unsupported unless a dedicated metadata extractor exists.
- **2026-12-27:** Directory preview backfill skips unsupported `kind: other` files, including DODI `.dd` parts, ISO/ZIP archives, and EXE installers, before resolving storage links or downloading bytes. It retains only a zero-byte staging marker and lightweight manifest record so file counts and retry reconciliation remain correct.
- **2026-12-26:** Upload tray polling performs one full snapshot on page load/refresh, then continues delta polling only while queued/uploading transfers are active. Explicit paused and awaiting-selection batches do not keep the poller alive, including paused batches serialized as `queued` because of queue rank. Determine activity from the complete reconciled server snapshot plus active local browser transfers, and wake the poller after local pause/resume actions.
- **2026-12-30:** CLOUD application/API traffic goes directly to the VM's HTTPS origin. Caddy terminates TLS on public port `8000` and proxies to one FastAPI process on `127.0.0.1:8001`; FastAPI serves the bundled React frontend and API together. Vercel may host the installable static shell, but it must not proxy feature requests. Keep all user-facing/copyable `/f/{share_id}` and `/s/{share_id}` links on `https://storelimitless.vercel.app`; the Vercel shell then calls the VM directly for folder listings, file data, downloads and streaming. Build CLOUD executables with the static frontend embedded; do not launch a second frontend server. Remove the old VM firewall exposure for port `5173`.
- **2026-12-27:** Explicit directory metadata recompute must use Discord chunk-backed range reads for video previews; never probe a fixed LAN/public share URL. Reconcile existing archive manifests against current file ID/name/type/size, preserve valid per-file metadata/assets, and regenerate only missing/invalid records. Persist per-file processed/skipped counts and current stage in `metadata.recompute.progress`; the details modal polls and displays this progress. Treat a missing or non-dict cached `directory.metadata` value as an empty metadata document before archive reconciliation.



## Global sequential transfer execution and Discord upload constraints

- `core/ingestion/groups.py` owns two distinct FIFO coordination layers: `global_transfer_scheduler` serializes complete top-level jobs across all sources, while `global_download_scheduler` serializes child-file work inside a grouped parent.
- Exactly one top-level task may be active application-wide. This includes browser single-file uploads, direct HTTP/Google Drive/YouTube links, HTTP directories, Google Drive folders, YouTube playlists, and torrents. Acquire the top-level gate before disk admission and hold it through source work, all Discord acknowledgements, metadata commit, writer/native shutdown, and staging cleanup.
- A grouped directory/folder/playlist/torrent is one top-level task. Its child files run sequentially in selected order; do not start two child source workers concurrently. Do not release the parent gate between children, or allow another top-level job to interleave.
- Waiting top-level jobs use one FIFO queue. Expose the active job and account-scoped queue ranks through `GET /auth/upload-batches` as `queue_snapshot.global_transfer`. Cancellation of a waiter removes only that waiter and advances the next task; cancellation of the active job must drain writers/native resources and cleanup before releasing the gate.
- Do not implement disk-capacity admission, disk-space queues, reservations, per-user disk lease caps, or size-based bypass. Exactly one transfer task runs at a time application-wide through the FIFO transfer-task queue. Physical free-space checks may fail a write if the filesystem is genuinely exhausted, but they must never delay or reorder task admission.
- The global transfer gate is not the Discord part-upload scheduler. Keep all actual Discord sends on the existing shared `Discord.upload()` / `Discord.upload_part()` path and preserve its process-wide 8-send cap and bounded payload-memory gate. Never add per-source upload pools.
- The global transfer scheduler is process-local and relies on the existing single-backend-process invariant. It must not leak task IDs or queue ranks across authenticated accounts.

## Upload Manager implementation constraints

- `core/ingestion/queue.py` owns the single process-wide FIFO transfer-task queue. It admits exactly one task at a time across every source. It must not perform disk-capacity admission or create disk-wait states.
- The UploadManager facade and compatibility ticket functions must share this one FIFO transfer queue. Never introduce another queue or source-specific admission authority.
- Do not reserve or pre-admit disk capacity. Keep only immediate physical free-space safety checks on actual writes.
- Keep task admission process-local and within the single-backend-process boundary.
- FIFO order is strict: no size-aware bypass, per-account cap, capacity fit check, or disk waiting.
- Every upload/import source uses the same canonical transfer queue. A grouped import keeps its top-level turn and runs exactly one child at a time; no source-specific task queue is allowed.




## Grouped source task migration constraints

- HTTP directory, Google Drive folder, and YouTube playlist submissions have one `ParentSourceJob` per source submission and one independent canonical `FileTask` per selected child. The parent is aggregation only and never owns a disk ticket.
- Single-file Google Drive and YouTube imports also register one parent and one child task. Existing HTTP directory/folder selection, YouTube selection, authentication, progress payloads, and upload-batch compatibility must remain unchanged.
- `core/ingestion/groups.py` owns grouped child registration and the `group_file_slot` adapter. It must delegate all disk admission, reservation growth, queue positions, and release to `upload_manager`; `start_group_member` is only a worker/cancellation registry, not a disk scheduler.
- Give every child a unique staging root inside `TRANSFER_PATH`. Keep that root inside the manager's admission lifetime and remove staged files before the context exits. Individual cancellation stops the matching worker; parent-batch cancellation must cancel every nonterminal child. Cancellation must drain native/threaded writers before releasing the lease.
- HTTP directory retries skip only a complete active database record matching exact destination directory, filename, actual source size, and all expected non-empty Discord references. Incomplete/missing records restart at byte zero. Size mismatches must requeue the same child task before payload writes; directory aggregate size must never be used for admission.
- Google Drive folder/single-file imports preserve the public-link authentication policy and gdown progress behavior. Use `GuardedWriter` for staged bytes; guarded writes must grow the active task reservation through the global scheduler before writing beyond its current budget.
- YouTube single videos and playlist entries remain separate tasks. Peak staging includes coexisting media inputs and merge output. The yt-dlp/FFmpeg/Android mux pipeline must remain unchanged; media hooks use scheduler-backed reservation growth and generated workspace is checked against the task budget before remote upload. Unknown sizes must fail closed or grow safely, never bypass the manager.
- Torrent progress must report partial received bytes, not only hash-verified pieces: use `handle.file_progress()` with default byte granularity for UI counters, sampled at a bounded interval. Keep `have_piece()` / `TorrentPieceLayout` as the independent safety gate for upload eligibility; byte progress must never authorize reading or uploading an incomplete piece.
- Torrent files use `group_file_slot` and the same process-wide Upload Manager as every other source. Never restore aggregate torrent reservations, a torrent-specific disk allocator, or a second per-file reservation system. Every selected file has its own task ID, isolated libtorrent session, native handle, staging root, peak requirement, progress, cancellation, and cleanup lifecycle. Despite isolated sessions, selected torrent children must execute sequentially under the one active parent transfer; do not run multiple selected files concurrently. Only the admitted file receives priority 4 in its own session, and all other files stay at priority 0. Wait for `file_prio_alert` after priority changes. Shared boundary pieces may still write neighbor bytes into that session's part-file, which must remain inside the admitted task root. Reserve the selected file size plus two piece lengths, then let the Upload Manager apply its allocation margin. Keep the lease until every upload/read worker has drained, the native handle is detached, the private session has no remaining handles, and the complete task root has been removed. The native libtorrent parallel-session/storage-safety regression tests are required; never assume file priorities alone prevent boundary-piece writes.

## Standardized upload file-task constraints

- `core/ingestion/task_models.py` defines the canonical transient `FileTask`, `FileTaskStatus`, transition table, and `ParentSourceJob` models. Keep task state in the process-wide `upload_manager`; do not persist scheduler/task/parent transient state in Redis or SQLite.
- Every file is an independent admission task. Parent source jobs are grouping and aggregate-progress records only; never admit or reserve disk for a parent as a substitute for its child files.
- Keep source-specific execution fields in the extensible task `metadata` mapping. Do not add one-off source columns to the common model unless multiple sources genuinely share the field.
- Use the documented lifecycle transition table. Terminal states are immutable; invalid transitions must fail explicitly. A cancelled active task's reservation remains held and visible until its writer and cleanup leave the admission context.
- Use `upload_manager.snapshot()` for the canonical in-memory queue snapshot. Queue positions are dynamic ranks, not ETAs. Preserve account ownership filtering and do not expose one user's tasks in another user's snapshot.
- `GET /auth/upload-batches/full` returns the complete account-scoped upload tray and canonical `queue_snapshot` for initial load/recovery. `GET /auth/upload-batches?since=REVISION` returns revisioned deltas only. Keep bounded delta history account-scoped; revision gaps force a full snapshot. The frontend stores its own tray snapshot, applies only upserts/deletions/changed queue fields, and falls back to the full endpoint after a base-revision mismatch. Preserve ownership filtering and avoid duplicate parent/child entries.
- PostgreSQL remains authoritative for durable file metadata and ordered Discord references. The in-memory task model is orchestration state only.


## Browser and direct HTTP task migration constraints

- Normal browser uploads and single-file direct HTTP imports must create one canonical `FileTask` per file through `upload_manager`. Use the existing upload job ID as the stable file-task ID so the existing status and queue-position endpoints continue to line up with global disk tickets.
- Browser batch IDs are parent source-job IDs only. Never register a browser batch as one disk reservation; pre-register every selected/appended browser file as its own manager task and individual ticket at batch creation/append. Keep the existing browser endpoints, chunk protocol, batch payloads, and frontend tray response compatible.
- Direct HTTP file imports must first identify and exclude HTTP directory listings, then create a deferred file-task record while the source size is probed. Enqueue the task individually once its size/peak requirement is known; unknown sizes must use the manager's guarded shared-unknown reservation.
- If a direct HTTP source reveals a larger size before payload writing, release the old lease and requeue the same logical task through `upload_manager.retry_file_task`. Preserve the bounded retry count and do not stage payload bytes before the corrected reservation is granted.
- Keep browser chunk ingress and staging cleanup inside the manager admission lifetime. Drain in-flight writes, stop the producer, and remove temporary artifacts before the reservation context exits.
- Route cancellation through `upload_manager.cancel_file_task` as well as the existing upload-worker cancellation path. A scheduler-granted lease that has not entered a writer context can be released immediately; an entered writer's reservation must remain held until its heartbeat/worker and cleanup drain.
- Torrent ingestion uses one canonical child FileTask per selected file and one parent-only torrent source job. Each selected child has its own isolated libtorrent session and unique manager-reserved root, but the parent-level global transfer gate ensures only one child runs at a time. Session isolation protects same-info-hash handles and staging paths; it is not permission to run selected files concurrently. Each session prioritizes only its selected file at priority 4 and all others at zero; await `file_prio_alert` after priority changes. The Upload Manager's byte reservations remain the disk-capacity authority. Each reservation covers the selected file plus two boundary-piece allowances and the manager's allocation margin; the native part-file stays inside that child's root. A Discord part is eligible only after `have_piece()` confirms every absolute torrent piece intersecting its file-relative range and `flush_verified_pieces()` receives the matching `cache_flushed_alert`. Production torrent uploads read the selected file's corresponding range directly from its libtorrent-managed staging file after that verification/flush gate; do not copy all piece buffers into Python caches or assemble a second full-size part buffer. Keep up to eight torrent part uploads in flight per selected child, and submit them through the shared `Discord.upload_part()` scheduler; the process-wide scheduler remains the final eight-upload cap. The no-staging-path `read_piece()` reader remains only for isolated compatibility tests. Use equal normal priority (4) for every piece intersecting the selected file and priority zero for all other pieces. The low-memory native profile caps peer connections at 24, outgoing requests at 96, cache at 256 blocks, queued disk I/O at 8 MiB, and open files at 16. This lets libtorrent's peer-aware picker request whichever selected-file pieces connected peers currently advertise, including later file ranges before earlier ones. The full selected file plus boundary allowance is staged on disk; the production path bypasses the in-memory piece cache and limits torrent part payloads to the shared eight-upload cap. Each Discord part remains gated by have_piece() for every intersecting piece and is uploaded as soon as verified and flushed. Record acknowledgements by original part index and keep final references ordered. Treat hash_failed_alert as a retryable peer-data rejection: invalidate that piece's read/flush cache and allow libtorrent to fetch and verify it again. Matching file_error_alert remains a fatal native storage failure. Reset piece priorities on cancellation before native cleanup. Continue uploading verified parts through the shared Discord part scheduler while the current torrent child owns the single global transfer turn. Index acknowledgements by original part number and count bytes only after successful responses. Do not unlink or truncate native file/part-file ranges while the handle remains active; uploaded bytes remain in the native root until all reads/uploads drain and the handle is detached, then remove the complete root before releasing its reservation. Drain upload/read workers, detach the handle, close the private session, and remove the complete task root before releasing the lease. Failure/cancellation of one child must not cancel or delete sibling child records; later children remain queued. Finalize metadata only after verified download size, expected part count, ordered references, and total acknowledged bytes all match. Never use aggregate torrent size or a torrent-specific disk scheduler.











