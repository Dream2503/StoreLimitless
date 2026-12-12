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
    if args.trace:
        profiler.enable_tracemalloc()
    try:
        before = profiler.allocation_snapshot() if args.trace else None
        samples = [profiler.sample(include_tracemalloc=args.trace)]
        if args.compare_seconds > 0:
            await asyncio.sleep(args.compare_seconds)
            samples.append(profiler.sample(include_tracemalloc=args.trace))
        if args.trace and before is not None:
            allocation_growth = profiler.compare_tracemalloc(before, limit=args.top)
        else:
            allocation_growth = None
        return {
            "report": "storelimitless-memory-baseline",
            "python": sys.version.split()[0],
            "implementation": platform.python_implementation(),
            "platform": platform.platform(),
            "tracemalloc_enabled": bool(args.trace),
            "sampling_interval_seconds": args.interval,
            "samples": samples,
            "allocation_growth_by_location": allocation_growth,
            "limitations": [
                "RSS/PSS includes native allocations and mapped memory; tracemalloc covers Python allocations only.",
                "The native estimate is RSS minus current traced bytes and is approximate, not a subsystem attribution.",
                "Torrent sessions are worker-local and are not counted by a new retaining registry.",
                "Discord.py, aiohttp, FFmpeg and yt-dlp are included in aggregate process memory; subsystem-specific attribution requires native/library instrumentation.",
                "Upload payload bytes are not inferred from scheduler slot counts; that metric is null until exact byte accounting exists.",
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
