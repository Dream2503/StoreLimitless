#!/usr/bin/env python3
"""Generate a one-shot or short-window StoreLimitless memory baseline report.

Examples:
  python -m scripts.benchmarks.memory_profile
  python -m scripts.benchmarks.memory_profile --trace --compare-seconds 60
  python -m scripts.benchmarks.memory_profile --interval 10 --samples 12 --output memory-report.json

tracemalloc is never enabled unless --trace is supplied. Reports contain
process/subsystem counts and allocation source locations, not user content.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import platform
import sys
from pathlib import Path

from core.memory_profile import MemoryProfiler


async def run(args) -> dict:
    profiler = MemoryProfiler(interval_seconds=args.interval, history_limit=args.samples)
    # Warm the sampler's lazy subsystem imports before starting tracemalloc. This
    # prevents importlib/Discord/Upload Manager bootstrap from being mislabeled
    # as allocation growth during the measured workload window.
    profiler.snapshot()
    if args.trace:
        profiler.enable_tracemalloc()
    try:
        before = profiler.allocation_snapshot() if args.trace else None
        samples = [profiler.sample(include_tracemalloc=False)]
        if args.compare_seconds > 0:
            await asyncio.sleep(args.compare_seconds)
        if args.trace and before is not None:
            allocation_growth = profiler.compare_tracemalloc(before, limit=args.top)
            samples.append(profiler.sample(include_tracemalloc=True))
        else:
            allocation_growth = None
        return {
            "report": "storelimitless-memory-baseline",
            "python": sys.version.split()[0],
            "implementation": platform.python_implementation(),
            "platform": platform.platform(),
            "tracemalloc_enabled": bool(args.trace),
            "tracemalloc_warmup_completed": True,
            "sampling_interval_seconds": args.interval,
            "samples": samples,
            "allocation_growth_by_location": allocation_growth,
            "limitations": [
                "RSS/PSS includes native allocations, mapped pages, and runtime memory; tracemalloc covers Python-traced allocations only.",
                "Native allocations from libtorrent, Discord.py/aiohttp, FFmpeg, yt-dlp and compression/media extensions are not attributed by tracemalloc.",
                "Torrent session memory reservations are estimates for admission, not measurements of libtorrent's actual native allocation.",
                "Discord active payload bytes count bytes-like payloads after the lazy factory runs; SDK/native copies are part of aggregate process RSS, not that counter.",
                "Memory admission uses process-local reservations plus fresh system/cgroup availability and RSS checks; it is not an OS hard limit.",
            ],
        }
    finally:
        if args.trace:
            profiler.stop_tracemalloc()

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", action="store_true", help="enable tracemalloc for this run only")
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--samples", type=int, default=120, help="bounded history capacity")
    parser.add_argument("--compare-seconds", type=float, default=0.0)
    parser.add_argument("--top", type=int, default=20)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.interval < 5 or args.samples < 1 or args.compare_seconds < 0 or args.top < 1:
        parser.error("interval must be >=5, samples/top positive, compare-seconds nonnegative")
    report = asyncio.run(run(args))
    rendered = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)


if __name__ == "__main__":
    main()
