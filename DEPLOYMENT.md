# StoreLimitless deployment and build configuration

This document describes the deployment topology currently implemented in this repository. It does not provision infrastructure or change deployment providers.

## Existing topology

| Component | Current responsibility | Deployment location |
|---|---|---|
| React/Vite frontend | Browser application and static share pages | Vercel project `store-limitless-frontend`, public URL `https://storelimitless.vercel.app` |
| CDN/registry Worker | Public stream/share routing, Quick Tunnel registration and discovery | Existing Cloudflare Worker at `https://cdn.storelimitless.workers.dev`, using its existing Workers KV binding |
| FastAPI backend | Authentication, PostgreSQL metadata, uploads, downloads, streaming and transient job coordination | One StoreLimitless desktop/server process; Android can run the same API locally inside the app |
| Durable metadata | Users, directories, files and chunk references | Existing PostgreSQL database |
| Remote file bytes | Discord storage channels | Existing Discord bot and configured dump channels |

Vercel hosts only the static frontend. The Cloudflare Worker is a routing/registry layer, not a FastAPI host or a shared job-state service. In CLOUD mode, the desktop backend opens its existing Cloudflare Quick Tunnel and registers that origin with the Worker. Android first uses the existing hosted backend discovery flow and can fall back to its embedded FastAPI runtime.

Do not add a second API deployment, Redis, a queue service, or another coordination service as part of routine deployment cleanup.

## Single-process backend requirement

The backend must run as **one process, one Uvicorn worker, and one active instance**. Upload jobs, progress, queues, sessions and locks live in native Python process memory. They are not shared across worker processes, containers, replicas, or separate machines.

Supported startup paths already configure Uvicorn with `workers=1`:

- Desktop/server runtime: `python -m core.main`
- Android embedded runtime: started by the Android application through `android/app/src/main/python/mobile_runtime.py`

The FastAPI lifespan validates the process and rejects spawned worker processes. If the hosting environment sets the standard `WEB_CONCURRENCY` variable, it must be exactly `1`; any other nonempty value causes startup to fail with a clear error. Gunicorn is rejected even with one worker; do not use Uvicorn `--workers` greater than one, multiple replicas, or an autoscaling backend service.

Vercel and Cloudflare Worker deployment settings do not start or scale this backend. Keep their existing roles unchanged.

## Dependencies and build inputs

- `requirements.txt` contains the desktop/server Python runtime dependencies.
- `android/requirements-mobile.txt` contains the Chaquopy-compatible Android runtime dependencies. Desktop-only Playwright, AsyncSSH and Python libtorrent packages remain excluded from Android.
- `frontend/package-lock.json` is the frontend npm dependency lockfile. Use `npm ci` when performing a clean frontend dependency installation.
- There is no tracked Python requirements lockfile. Desktop dependency environments are fingerprinted from `requirements.txt`; Android dependencies are installed by Chaquopy from `requirements-mobile.txt`.
- No Dockerfile, Docker Compose file, GitHub Actions workflow, Procfile, or separate backend service manifest is present in the current repository tree.
- No Redis dependency, Redis environment variable, Redis server, or Redis startup step is required. Process-local state uses the Python standard library.

Do not remove or replace unrelated dependencies while cleaning deployment configuration.

## Build and release commands

Run release operations only when their side effects are intended. The root `build.sh` is the public orchestrator; scripts under `scripts/internal/` are implementation details.

| Command | Effect |
|---|---|
| `./build.sh android` | Builds the Android APK only and may update the APK GitHub release asset when publication is enabled |
| `./build.sh backend false` | Builds Linux/Windows desktop executables and Android locally, without GitHub release uploads; does not deploy Vercel |
| `./build.sh frontend` | Deploys the existing Vercel frontend and builds Android; may update the APK release asset |
| `./build.sh proxy` | Deploys the existing Cloudflare CDN Worker |
| `./build.sh false` | Runs the full build and Vercel deployment, but keeps GitHub release artifacts local |

The desktop builder installs from `requirements.txt` for Linux and Windows. The Android builder installs the configured JDK, Node.js, Gradle and Android SDK toolchain, then Chaquopy installs `android/requirements-mobile.txt`. The Vercel builder installs from the existing frontend package manifest/lockfile and deploys the existing static project.

Do not run these commands as a syntax check: they may install tools, contact providers, deploy, or publish release assets.

## Configuration and secrets

The current source build reads required literal configuration assignments from the local-only `core/utils/env.py`. That file is deliberately not tracked and must never be replaced with a committed credentials template.

Required values:

- `DATABASE_URL`: PostgreSQL connection URL.
- `SECRET_KEY`: JWT signing secret, at least 32 characters.
- `DISCORD_TOKEN`: Discord bot token.
- `DISCORD_FILE_DUMP_IDS`: nonempty list of unique positive Discord channel IDs.
- `GOOGLE_API_KEY`: optional Google API key.

The Android build currently embeds selected configuration values in its APK runtime asset. Treat those APKs as private, credential-bearing artifacts. Do not publish or distribute them. A future move to runtime secret injection is a separate security redesign, not part of this deployment cleanup.

The Cloudflare Worker receives the derived `TUNNEL_REGISTRATION_KEY`, not the raw `SECRET_KEY`. The Vercel frontend receives the existing public API gateway URL at build time. Keep credentials out of source control, frontend bundles, logs and public artifacts.

## Configuration audit boundaries

The current repository contains no Docker or Compose deployment, no GitHub Actions workflow, and no standalone backend hosting manifest to edit. There is no committed environment template; the local-only `core/utils/env.py` remains the source-build configuration and must not be replaced with a committed secrets template. The Vercel configuration is frontend-only. Do not add placeholder deployment providers, empty service definitions, or extra services merely to create files for this audit.
