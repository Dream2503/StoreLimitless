#!/usr/bin/env bash
set -euo pipefail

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

usage() {
  echo "Usage: $0 <python-pid> [duration-seconds] [output.svg]" >&2
  echo "Example: $0 12345 90 /tmp/storelimitless-torrent.svg" >&2
  exit 2
}

[[ $# -ge 1 && $# -le 3 ]] || usage
PID="$1"
DURATION="${2:-90}"
OUTPUT="${3:-/tmp/storelimitless-torrent-$(date +%Y%m%d-%H%M%S).svg}"

[[ "$PID" =~ ^[0-9]+$ ]] || usage
[[ "$DURATION" =~ ^[0-9]+$ ]] || usage
(( DURATION >= 10 && DURATION <= 600 )) || {
  echo "Duration must be between 10 and 600 seconds." >&2
  exit 2
}
kill -0 "$PID" 2>/dev/null || {
  echo "Process $PID does not exist or is not accessible." >&2
  exit 1
}
command -v py-spy >/dev/null 2>&1 || {
  echo "py-spy is not installed. Install it with: python3 -m pip install py-spy" >&2
  exit 1
}

mkdir -p "$(dirname "$OUTPUT")"
echo "Profiling PID $PID for $DURATION seconds."
echo "Reproduce a normal torrent download during this capture."
echo "Output: $OUTPUT"
py-spy record --native --rate 99 --duration "$DURATION" --pid "$PID" --output "$OUTPUT"
echo "Profile saved to: $OUTPUT"
