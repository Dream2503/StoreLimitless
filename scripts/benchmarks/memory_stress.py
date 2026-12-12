"""Repeatable bounded workload and memory soak for StoreLimitless.

Run from the repository root:
  python -m scripts.benchmarks.memory_stress --batches 25 --tasks-per-batch 250
  python -m scripts.benchmarks.memory_stress --batches 25 --tasks-per-batch 250 --trace-python --output data/memory-stress.json

This is a deterministic in-process stress harness. It does not contact Discord,
PostgreSQL, YouTube, HTTP origins, or public torrent peers and must not be
reported as a live end-to-end transfer benchmark.
"""
from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import platform
import statistics
import sys
import time
import tracemalloc
from pathlib import Path
from typing import Any

from core.memory_profile import MemoryProfiler
from core.ingestion.queue import UploadManager
from core.ingestion.task_models import FileTaskStatus
from core.transfers.upload_scheduler import FairUploadScheduler


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * percentile))))
    return ordered[index]


def _summary(values: list[float]) -> dict[str, float]:
    return {
        "count": len(values),
        "median_ms": round(statistics.median(values) * 1000, 3) if values else 0.0,
        "p95_ms": round(_percentile(values, 0.95) * 1000, 3),
        "max_ms": round(max(values) * 1000, 3) if values else 0.0,
    }


def _system_available_memory() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _base_metrics() -> dict[str, Any]:
    sample = MemoryProfiler().snapshot(include_tracemalloc=tracemalloc.is_tracing())
    sample["system_available_memory_bytes"] = _system_available_memory()
    try:
        loop = asyncio.get_running_loop()
        sample["asyncio_retained_tasks"] = sum(
            1 for task in asyncio.all_tasks(loop) if not task.done()
        )
    except RuntimeError:
        sample["asyncio_retained_tasks"] = None
    return sample


def _minimal_resource_manager() -> MemoryResourceManager:
    config = ResourceManagerConfig(
        budget_bytes=256 * MIB,
        emergency_headroom_bytes=256 * MIB,
        minimum_available_bytes=64 * MIB,
        elevated_available_bytes=512 * MIB,
        high_available_bytes=320 * MIB,
        critical_available_bytes=192 * MIB,
        elevated_process_rss_bytes=384 * MIB,
        high_process_rss_bytes=448 * MIB,
        critical_process_rss_bytes=512 * MIB,
    )
    return MemoryResourceManager(
        config,
        memory_reader=lambda: {
            "effective_available_bytes": 4 * 1024 * MIB,
            "process_rss_bytes": 64 * MIB,
            "system_total_bytes": 8 * 1024 * MIB,
        },
    )


def _reservation_accounting(sample: dict[str, Any]) -> dict[str, Any]:
    """Keep estimated admission counters separate from process measurements."""
    manager = sample.get("resource_manager") or {}
    return {
        "reserved_estimated_bytes": manager.get("reserved_bytes"),
        "estimated_reserved_categories": manager.get("categories"),
        "observed_bytes": None,
        "observed_bytes_note": (
            "Reservation observed_bytes are internal per-operation observations, "
            "not a complete process/native allocation measurement. Process RSS/PSS/"
            "anonymous memory are measured separately."
        ),
    }


def _comparison_config(report: dict[str, Any]) -> dict[str, Any]:
    workload = report.get("workload") or {}
    environment = report.get("environment") or {}
    return {
        "python": environment.get("python"),
        "implementation": environment.get("implementation"),
        "platform": environment.get("platform"),
        "batches": workload.get("batches"),
        "tasks_per_batch": workload.get("tasks_per_batch"),
        "scheduler_producers": workload.get("scheduler_producers"),
        "scheduler_parts_per_producer": workload.get("scheduler_parts_per_producer"),
        "scheduler_upload_limit": workload.get("scheduler_upload_limit"),
        "python_tracing_enabled": workload.get("python_tracing_enabled"),
    }


def compare_reports(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """Compare reports only when runtime and workload settings match."""
    baseline_config = _comparison_config(baseline)
    candidate_config = _comparison_config(candidate)
    comparable = baseline_config == candidate_config
    measured: dict[str, dict[str, int | float | None]] = {}
    for metric in ("rss_bytes", "pss_bytes", "anonymous_bytes"):
        before = (baseline.get("final") or {}).get(metric)
        after = (candidate.get("final") or {}).get(metric)
        delta = after - before if isinstance(before, (int, float)) and isinstance(after, (int, float)) else None
        measured[metric] = {
            "baseline_bytes": before if isinstance(before, (int, float)) else None,
            "candidate_bytes": after if isinstance(after, (int, float)) else None,
            "delta_bytes": delta,
            "delta_percent": round(delta / before * 100, 3)
                if delta is not None and before else None,
        }
    return {
        "comparable": comparable,
        "comparison_valid": comparable,
        "configuration_matches": comparable,
        "baseline_configuration": baseline_config,
        "candidate_configuration": candidate_config,
        "measured_process_memory": measured,
        "reservation_accounting_is_not_process_memory": True,
        "interpretation": (
            "Same-workload diagnostic comparison only. Repeat on the same target host "
            "under equivalent idle/service conditions; this does not isolate causality "
            "or prove a memory ceiling."
        ),
    }


async def _scheduler_probe(limit: int, producers: int, parts: int) -> dict[str, int]:
    scheduler = FairUploadScheduler(limit)
    gate = asyncio.Event()
    reached = asyncio.Event()
    loaded = 0
    active = 0
    peak = 0

    async def submit(producer_id: int, part_id: int) -> int:
        producer = (producer_id, part_id // 1_000_000)

        async def load() -> bytes:
            nonlocal loaded
            loaded += 1
            return bytes(4096)

        async def send(payload: bytes) -> int:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active >= limit:
                reached.set()
            try:
                await gate.wait()
                return len(payload)
            finally:
                active -= 1

        return await scheduler.submit(producer, load, send)

    async def run_producer(producer_id: int) -> list[int]:
        return await asyncio.gather(*[
            submit(producer_id, part) for part in range(parts)
        ])

    jobs = [
        asyncio.create_task(run_producer(producer))
        for producer in range(producers)
    ]
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)
        before_release = {
            "active_slots": scheduler.active_count,
            "active_payloads": scheduler.active_payload_count,
            "pending_parts": scheduler.pending_count,
            "payloads_loaded": loaded,
            "peak_concurrent_sends": peak,
        }
    finally:
        gate.set()
        await asyncio.gather(*jobs, return_exceptions=True)
    return {
        **before_release,
        "active_slots_after_drain": scheduler.active_count,
        "pending_after_drain": scheduler.pending_count,
        "active_payload_bytes_after_drain": scheduler.active_payload_bytes,
    }


async def run(args: argparse.Namespace) -> dict[str, Any]:
    profiler = MemoryProfiler()
    tracemalloc_started_here = False
    if args.trace_python and not tracemalloc.is_tracing():
        tracemalloc.start(10)
        tracemalloc_started_here = True

    if args.sample_interval > 0:
        profiler.interval_seconds = max(5.0, args.sample_interval)
        await profiler.start()
    gc.collect()
    baseline = _base_metrics()
    baseline_tasks = baseline.get("metrics", {}).get("file_tasks")
    baseline_parents = baseline.get("metrics", {}).get("parent_tasks")
    baseline_reservations = (baseline.get("resource_manager") or {}).get("reservation_count")

    per_batch: list[dict[str, Any]] = []
    operation_latencies: list[float] = []
    batch_latencies: list[float] = []
    try:
        for batch_index in range(args.batches):
            manager = UploadManager()
            parent_id = f"memory-stress-parent-{batch_index}"
            manager.register_parent_job(
                parent_id, username="memory-stress", source_type="synthetic",
                name=f"stress batch {batch_index}",
            )
            started = time.perf_counter()
            batch_ids: list[str] = []
            for task_index in range(args.tasks_per_batch):
                task_id = f"memory-stress-{batch_index}-{task_index}"
                batch_ids.append(task_id)
                await manager.register_file_task(
                    task_id=task_id,
                    parent_source_job_id=parent_id,
                    username="memory-stress",
                    source_type=("browser" if task_index % 2 == 0 else "http"),
                    original_filename=f"payload-{task_index}.bin",
                    estimated_size=1024 * 1024,
                    peak_staging_requirement=1024 * 1024,
                    defer_admission=True,
                )
            for task_id in batch_ids:
                operation_start = time.perf_counter()
                manager.transition_task(task_id, FileTaskStatus.ADMITTED)
                manager.transition_task(task_id, FileTaskStatus.UPLOADING)
                manager.update_task_progress(task_id, 1024 * 1024, 1024 * 1024)
                manager.transition_task(task_id, FileTaskStatus.COMPLETED)
                operation_latencies.append(time.perf_counter() - operation_start)
            snapshot_start = time.perf_counter()
            snapshot = await manager.snapshot(username="memory-stress")
            snapshot_duration = time.perf_counter() - snapshot_start
            terminal_count = sum(
                item["status"] in {"completed", "failed", "cancelled", "skipped"}
                for item in snapshot["tasks"]
            )
            batch_duration = time.perf_counter() - started
            batch_latencies.append(batch_duration)
            per_batch.append({
                "batch": batch_index + 1,
                "tasks_registered": len(batch_ids),
                "tasks_in_snapshot": len(snapshot["tasks"]),
                "terminal_tasks": terminal_count,
                "snapshot_latency_ms": round(snapshot_duration * 1000, 3),
                "batch_latency_ms": round(batch_duration * 1000, 3),
            })
            if terminal_count != args.tasks_per_batch:
                raise RuntimeError(
                    f"Batch {batch_index + 1}: expected {args.tasks_per_batch} terminal tasks, got {terminal_count}"
                )
            del snapshot, manager, batch_ids
            gc.collect()
            per_batch[-1]["post_gc_rss_bytes"] = _base_metrics().get("rss_bytes")

        scheduler_report = await _scheduler_probe(8, args.scheduler_producers, args.scheduler_parts)
        gc.collect()
        final = _base_metrics()
        final_tasks = final.get("metrics", {}).get("file_tasks")
        final_parents = final.get("metrics", {}).get("parent_tasks")
        final_reservations = (final.get("resource_manager") or {}).get("reservation_count")
        task_delta = (
            final_tasks - baseline_tasks
            if isinstance(final_tasks, int) and isinstance(baseline_tasks, int) else None
        )
        parent_delta = (
            final_parents - baseline_parents
            if isinstance(final_parents, int) and isinstance(baseline_parents, int) else None
        )
        if task_delta not in (0, None) or parent_delta not in (0, None):
            raise RuntimeError(
                f"Global Upload Manager registry changed during isolated batches: tasks_delta={task_delta}, parents_delta={parent_delta}"
            )
        if final_reservations != baseline_reservations:
            raise RuntimeError(
                "Resource Manager reservations did not return to baseline: "
                f"before={baseline_reservations}, after={final_reservations}"
            )
        report = {
            "benchmark": "storelimitless_phase12_memory_stress",
            "mode": "synthetic_in_process_no_external_services",
            "environment": {
                "python": sys.version.split()[0],
                "implementation": platform.python_implementation(),
                "platform": platform.platform(),
                "pid": os.getpid(),
            },
            "workload": {
                "batches": args.batches,
                "tasks_per_batch": args.tasks_per_batch,
                "total_tasks": args.batches * args.tasks_per_batch,
                "scheduler_producers": args.scheduler_producers,
                "scheduler_parts_per_producer": args.scheduler_parts,
                "scheduler_upload_limit": 8,
                "python_tracing_enabled": tracemalloc.is_tracing(),
            },
            "baseline": baseline,
            "final": final,
            "reservation_accounting": {
                "baseline": _reservation_accounting(baseline),
                "final": _reservation_accounting(final),
            },
            "deltas": {
                "rss_bytes": (
                    final["rss_bytes"] - baseline["rss_bytes"]
                    if final.get("rss_bytes") is not None and baseline.get("rss_bytes") is not None else None
                ),
                "pss_bytes": (
                    final["pss_bytes"] - baseline["pss_bytes"]
                    if final.get("pss_bytes") is not None and baseline.get("pss_bytes") is not None else None
                ),
                "anonymous_bytes": (
                    final["anonymous_bytes"] - baseline["anonymous_bytes"]
                    if final.get("anonymous_bytes") is not None and baseline.get("anonymous_bytes") is not None else None
                ),
                "tracemalloc_current_bytes": (
                    final.get("tracemalloc", {}).get("current_bytes", 0)
                    - baseline.get("tracemalloc", {}).get("current_bytes", 0)
                    if baseline.get("tracemalloc") and final.get("tracemalloc") else None
                ),
                "file_task_registry_count": task_delta,
                "parent_task_registry_count": parent_delta,
                "resource_reservation_count": (
                    final_reservations - baseline_reservations
                    if isinstance(final_reservations, int) and isinstance(baseline_reservations, int)
                    else None
                ),
            },
            "scheduler_stress": scheduler_report,
            "latency": {
                "task_transition_milliseconds": _summary(operation_latencies),
                "batch_milliseconds": _summary(batch_latencies),
            },
            "batches": per_batch,
            "acceptance": {
                "task_registry_returned_to_baseline": task_delta in (0, None),
                "parent_registry_returned_to_baseline": parent_delta in (0, None),
                "resource_reservations_returned_to_baseline": final_reservations == baseline_reservations,
                "shared_scheduler_never_exceeded_eight": scheduler_report["peak_concurrent_sends"] <= 8,
                "payloads_loaded_only_for_admitted_slots": scheduler_report["payloads_loaded"] == 8,
                "scheduler_drained": (
                    scheduler_report["active_slots_after_drain"] == 0
                    and scheduler_report["pending_after_drain"] == 0
                    and scheduler_report["active_payload_bytes_after_drain"] == 0
                ),
                "memory_ceiling_declared": False,
            },
            "limitations": [
                "Synthetic task lifecycle and scheduler stress only; no live API or external source I/O.",
                "Native libtorrent/FFmpeg allocation breakdown is not available from tracemalloc.",
                "Network throughput, HTTP API latency, range streaming, account isolation and selected-file behavior require live integration workloads.",
                "A single process RSS/PSS sample delta is diagnostic, not proof of no long-term memory growth; compare repeated soak runs on the target VM.",
            ],
        }
        return report
    finally:
        if profiler._task is not None:
            await profiler.stop()
        if tracemalloc_started_here and tracemalloc.is_tracing():
            tracemalloc.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batches", type=int, default=10)
    parser.add_argument("--tasks-per-batch", type=int, default=100)
    parser.add_argument("--scheduler-producers", type=int, default=24)
    parser.add_argument("--scheduler-parts", type=int, default=3)
    parser.add_argument("--sample-interval", type=float, default=0.0,
                        help="Enable periodic profiler sampling; minimum interval is 5 seconds.")
    parser.add_argument("--trace-python", action="store_true",
                        help="Enable tracemalloc for this run. Adds overhead and only traces Python allocations.")
    parser.add_argument("--output", type=Path,
                        help="Optional JSON output path. Parent directory must already exist.")
    parser.add_argument("--compare-to", type=Path,
                        help="Optional prior JSON report; adds a same-configuration diagnostic comparison.")
    args = parser.parse_args()
    if args.batches < 1 or args.tasks_per_batch < 1:
        parser.error("--batches and --tasks-per-batch must be positive")
    if args.scheduler_producers < 8 or args.scheduler_parts < 1:
        parser.error("--scheduler-producers must be at least 8 and --scheduler-parts positive")
    report = asyncio.run(run(args))
    if args.compare_to:
        try:
            previous = json.loads(args.compare_to.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            parser.error(f"Could not read --compare-to report: {error}")
        if not isinstance(previous, dict):
            parser.error("--compare-to must contain a JSON object report")
        report["comparison"] = compare_reports(previous, report)
    rendered = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()
