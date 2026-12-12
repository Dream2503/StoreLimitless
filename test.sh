#!/usr/bin/env bash
set -Eeuo pipefail

# Run every automated test suite currently maintained by StoreLimitless.
ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="${PYTHON:-python3}"
NODE_BIN="${NODE:-node}"

for executable in "$PYTHON_BIN" "$NODE_BIN"; do
  if ! command -v "$executable" >/dev/null 2>&1; then
    printf 'ERROR: required test runtime not found: %s\n' "$executable" >&2
    printf 'Install the missing runtime or set PYTHON/NODE to its executable path.\n' >&2
    exit 127
  fi
done

if [[ ! -d tests ]]; then
  printf 'ERROR: tests/ directory is missing.\n' >&2
  exit 1
fi

mapfile -d '' -t NODE_TEST_FILES < <(
  find tests -type f \( -name '*.test.mjs' -o -name '*.spec.mjs' \) -print0 | sort -z
)

if (( ${#NODE_TEST_FILES[@]} == 0 )); then
  printf 'ERROR: no Node.js test files (*.test.mjs or *.spec.mjs) were found under tests/.\n' >&2
  exit 1
fi

printf '\n== StoreLimitless automated tests ==\n'
printf 'Repository: %s\n' "$ROOT_DIR"
printf 'Python: %s (%s)\n' "$PYTHON_BIN" "$("$PYTHON_BIN" --version 2>&1)"
printf 'Node.js: %s (%s)\n' "$NODE_BIN" "$("$NODE_BIN" --version)"
printf 'Node test files: %s\n' "${#NODE_TEST_FILES[@]}"

printf '\n== Python unit tests ==\n'
"$PYTHON_BIN" -m unittest discover -s tests -v

printf '\n== Cloudflare / Node.js tests ==\n'
"$NODE_BIN" --test "${NODE_TEST_FILES[@]}"

printf '\nAll StoreLimitless automated test suites passed.\n'
