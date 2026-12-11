#!/usr/bin/env python3
"""Repeatable, non-gating microbenchmarks for Upload Manager progress paths.

Run from the repository root:
    python -m scripts.benchmarks.upload_manager_phase8 --sizes 1000 10000 50000 --repeats 5

The harness uses fresh UploadManager instances and deferred-admission FileTasks.
It does not start the global disk scheduler, create staging files, call Discord,
or require database credentials. Results are diagnostic, not CI pass/fail limits.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import platform
import statistics
import sys
from time import perf_counter

from core.ingestion.queue import UploadManager
from core.ingestion.task_models import FileTaskStatus


def _median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


async def benchmark_size(size: int, repeats: int) -> dict[str, object]:
    progress_samples: list[float] = []
    snapshot_samples: list[float] = []
    probe_summaries: list[dict[str, float | int]] = []
    output_counts: list[int] = []

    for repeat in range(repeats):
        manager = UploadManager()
        parent = manager.register_parent_job(
            f"phase8-{size}-{repeat}",
            username="benchmark",
            source_type="benchmark",
            name=f"{size} child benchmark",
        )
        tasks = []
        for index in range(size):
            # Defer admission: benchmarking must not touch the real disk queue.
            task = await manager.register_file_task(
                task_id=f"phase8-{size}-{repeat}-{index}",
                parent_source_job_id=parent.job_id,
                username="benchmark",
                source_type="benchmark",
                original_filename=f"child-{index}.bin",
                estimated_size=4096,
                peak_staging_requirement=4096,
                defer_admission=True,
            )
            tasks.append(task)

        # Put one task in the active bucket before measuring byte deltas.
        manager.transition_task(tasks[0].task_id, FileTaskStatus.ADMITTED)
        probe = manager.enable_parent_refresh_probe()
        started = perf_counter()
        for update_index in range(1000):
            manager.update_task_progress(
                tasks[0].task_id,
                (update_index + 1) % 4096,
                4096,
                "Benchmarking progress",
            )
        progress_samples.append(perf_counter() - started)
        measured = manager.disable_parent_refresh_probe()
        probe_summaries.append(measured)

        started = perf_counter()
        snapshot = await manager.snapshot(username="benchmark")
        snapshot_samples.append(perf_counter() - started)
        output_counts.append(len(snapshot["tasks"]))

        # Keep local references intentionally short-lived per repeat.
        del snapshot, tasks, manager, parent, probe

    return {
        "children": size,
        "updates_per_repeat": 1000,
        "repeats": repeats,
        "progress_update_median_ms": round(_median(progress_samples) * 1000, 3),
        "progress_update_samples_ms": [round(value * 1000, 3) for value in progress_samples],
        "snapshot_median_ms": round(_median(snapshot_samples) * 1000, 3),
        "snapshot_samples_ms": [round(value * 1000, 3) for value in snapshot_samples],
        "snapshot_task_counts": output_counts,
        "parent_probe_medians": {
            key: _median([float(sample.get(key, 0)) for sample in probe_summaries])
            for key in ("refreshes", "child_inspections", "existing_children", "progress_updates",
                        "elapsed_seconds", "progress_elapsed_seconds")
        },
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[1000, 10000, 50000])
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")
    if any(size < 1 for size in args.sizes):
        parser.error("--sizes values must be positive")

    report = {
        "benchmark": "upload_manager_phase8",
        "python": sys.version.split()[0],
        "implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "timer": "time.perf_counter",
        "notes": [
            "Synthetic in-memory workload; no disk, database, Discord or libtorrent I/O.",
            "Progress update path is measured with 1,000 updates to one child after sibling registration.",
            "Snapshot serialization intentionally includes all tasks and therefore scales with returned history.",
            "Use medians and compare on the same machine/interpreter; do not treat timings as production throughput.",
        ],
        "results": [],
    }
    for size in args.sizes:
        report["results"].append(await benchmark_size(size, args.repeats))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
