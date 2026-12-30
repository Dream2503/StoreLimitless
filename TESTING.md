# Running tests

Run these commands from the repository root.

## Python

Install the Python runtime dependencies and pytest plugins:

```bash
python -m pip install -r requirements.txt
python -m pip install pytest pytest-asyncio
```

Run every Python test:

```bash
./scripts/run_tests.sh
# equivalent:
python -m pytest tests
```

Warnings are treated as errors by the shared pytest configuration. The only
exception is the upstream `audioop` deprecation emitted while Discord.py is imported
on Python 3.12; it is narrowly ignored so unrelated deprecations still fail tests.

Useful narrower modes:

```bash
./scripts/run_tests.sh unit       # tests not marked native/integration
./scripts/run_tests.sh native     # optional native-engine tests
./scripts/run_tests.sh collect    # list every collected test
python -m pytest tests -vv        # verbose test names
python -m pytest tests -x         # stop at first failure
python -m pytest tests --lf       # rerun last failures
python -m pytest tests/test_directory_metadata.py -vv
python -m pytest tests/test_backfill_file_descriptions.py -vv
```

The suite uses safe placeholders only when the ignored, local-only
`core/utils/env.py` is absent. A real local environment module is loaded when
present. Unit tests do not connect to production services or use production
credentials. Native libtorrent tests use a local in-process torrent and are
skipped when `python-libtorrent` is not installed. Install it separately to
exercise the native engine:

```bash
python -m pip install libtorrent==2.1.3
./scripts/run_tests.sh native
```

## Frontend

```bash
cd frontend
npm ci
node --test tests/*.test.js
npm run lint
npm run build
```

## Cloudflare Worker

The Worker has a Node built-in test file and does not require a package script:

```bash
node --test backend/cloudflare/worker.spec.mjs
```

## Full local regression pass

```bash
./scripts/run_tests.sh all
(cd frontend && npm ci && node --test tests/*.test.js && npm run lint && npm run build)
node --test backend/cloudflare/worker.spec.mjs
```

The description backfill skips unsupported formats before starting Discord, avoids loading complete account snapshots, and downloads required chunks in bounded batches. It keeps the existing JSON description keys and values unchanged.

Do not point tests at production credentials or a production database. Any future
tests needing external resources must use the `integration` marker and dedicated
throwaway services/credentials.


Description lifecycle tests:

```bash
python -m pytest tests/test_file_descriptions.py tests/test_backfill_file_descriptions.py -vv
```
