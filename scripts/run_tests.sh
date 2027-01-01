#!/usr/bin/env bash
set -Eeuo pipefail

# Demote this script and all child processes on Linux. nice 19 is the
# lowest normal CPU priority; ionice idle class (3) is the lowest I/O class.
if [[ "$(uname -s)" == "Linux" ]]; then
    if command -v renice >/dev/null 2>&1; then
        renice -n 19 -p "$" >/dev/null 2>&1 || true
    fi
    if command -v ionice >/dev/null 2>&1; then
        ionice -c 3 -p "$" >/dev/null 2>&1 || true
    fi
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

MODE="${1:-all}"
shift || true

case "$MODE" in
  all)
    # Run every Python test, including tests that self-skip when optional
    # native libraries are unavailable.
    exec python -m pytest tests "$@"
    ;;
  unit)
    # Exclude opt-in tests that need native engines or external services.
    exec python -m pytest tests -m "not native and not integration" "$@"
    ;;
  native)
    exec python -m pytest tests -m native "$@"
    ;;
  collect)
    exec python -m pytest --collect-only -q tests "$@"
    ;;
  *)
    echo "Usage: $0 [all|unit|native|collect] [pytest options...]" >&2
    exit 2
    ;;
esac
