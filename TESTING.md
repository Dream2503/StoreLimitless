# Running tests

Run these commands from the repository root.

## Python

Install the Python test/runtime dependencies (the repository currently keeps
these in the root requirements file):

```bash
python -m pip install -r requirements.txt
python -m pip install pytest
```

Run every Python test:

```bash
./scripts/run_tests.sh
# equivalent:
python -m pytest tests
```

Useful narrower modes:

```bash
./scripts/run_tests.sh unit       # tests not marked native/integration
./scripts/run_tests.sh native     # optional native-engine tests
./scripts/run_tests.sh collect    # list every collected test
python -m pytest tests -vv        # verbose test names
python -m pytest tests -x         # stop at first failure
python -m pytest tests --lf       # rerun last failures
python -m pytest tests/test_directory_metadata.py -vv
```

The suite is designed to avoid production accounts and external services.
Native libtorrent tests use a local in-process torrent. They are skipped when
`python-libtorrent` is not installed. Install it separately when you want to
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

From the repository root, if the worker test dependencies are installed:

```bash
cd backend/cloudflare
npm test
```

## Full local regression pass

```bash
./scripts/run_tests.sh all
(cd frontend && npm ci && node --test tests/*.test.js && npm run lint && npm run build)
```

Do not point tests at production credentials or a production database. Any future
tests needing external resources must use the `integration` marker and dedicated
throwaway services/credentials.
