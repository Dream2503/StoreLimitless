# Torrent CPU profiling

Use this procedure before changing libtorrent limits, polling intervals, piece selection, or upload concurrency. It captures the running process, including Python stacks and native stacks where the platform and symbols permit.

## 1. Keep the baseline configuration

The selected-file torrent profile is kept at its original peer settings for the baseline:

- 24 peer connections
- connection speed 12
- torrent connect boost 12

Do not change these values during the first capture.

## 2. Find the StoreLimitless Python process

On the VM, run:

```bash
pgrep -af 'uvicorn|python.*StoreLimitless|python.*core'
```

Identify the PID that owns the active torrent download. If multiple workers are running, profile the worker handling the torrent, not just the parent process.

## 3. Capture a 90-second profile during a real download

From the repository root:

```bash
chmod +x scripts/profile_torrent_cpu.sh
./scripts/profile_torrent_cpu.sh <PID> 90 /tmp/torrent-cpu.svg
```

If Linux denies process attachment, run the script with the permissions required to inspect that process (often `sudo`). Keep the same user/process environment where possible.

The script uses py-spy at 99 samples per second with native stack collection enabled. The SVG is a flame graph: wider frames represent more sampled CPU time. Native libtorrent frames may be less descriptive if the installed library has no usable symbols.

## 4. Capture an idle baseline

Capture another 60-90 seconds with the same process and no active torrent transfer:

```bash
./scripts/profile_torrent_cpu.sh <PID> 60 /tmp/idle-cpu.svg
```

Compare the active-download flame graph with the idle graph. This separates torrent-related work from background application activity.

## 5. Read the results

Look for the widest stacks and group them into:

- **libtorrent/native:** piece hashing, peer protocol, encryption, disk I/O, alert handling.
- **Python torrent loop:** `handle.status()`, `file_progress()`, piece readiness scans, progress publication.
- **Discord upload path:** payload reads, HTTP/client work, retries, serialization.
- **Other application work:** database, event loop, logging, unrelated requests.

A Python-only profiler is not sufficient for this investigation because much of libtorrent executes in native C++ threads. Use the native sampling profile as the primary evidence.

## 6. Record comparable throughput

For each capture, record:

- torrent name and approximate size
- active peer and seed counts
- native torrent download rate
- Discord upload rate
- process CPU percentage and VM CPU utilization
- whether the profile was active-download or idle

Do not compare runs with different torrents, peer availability, network conditions, or upload destinations. First identify the dominant CPU stacks; only then change one variable at a time and repeat the capture.
