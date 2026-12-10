"""Torrent disk-admission policy tests with deterministic simulated capacity."""

from __future__ import annotations

import asyncio
import unittest

from core.ingestion.groups import start_group_member
from core.ingestion.queue import choose_fitting, reservation_bytes
from core.torrent.pieces import torrent_peak_staging_requirement


GIB = 1024 ** 3
MIB = 1024 ** 2


class TorrentPeakAdmissionTests(unittest.TestCase):
    def test_peak_includes_two_piece_boundary_allowances_and_manager_margin(self):
        peak = torrent_peak_staging_requirement(30 * GIB, 16 * MIB)
        self.assertEqual(peak, 30 * GIB + 32 * MIB)
        self.assertGreater(reservation_bytes(peak), peak)

    def test_simulated_100_gib_budget_admits_30_40_20_gib_files(self):
        available = 100 * GIB
        active = []
        for name, size in (("A", 30 * GIB), ("B", 40 * GIB), ("C", 20 * GIB)):
            peak = torrent_peak_staging_requirement(size, 16 * MIB)
            self.assertEqual(choose_fitting([(name, peak)], available, len(active)), name)
            cost = reservation_bytes(peak)
            active.append((name, cost))
            available -= cost
        self.assertGreater(available, 0)
        fourth_peak = torrent_peak_staging_requirement(20 * GIB, 16 * MIB)
        self.assertIsNone(choose_fitting([("D", fourth_peak)], available, len(active)))

    def test_oversized_combination_is_blocked_but_smaller_file_fits(self):
        capacity = 100 * GIB
        large_peak = torrent_peak_staging_requirement(70 * GIB, 16 * MIB)
        remaining = capacity - reservation_bytes(large_peak)
        too_large = torrent_peak_staging_requirement(40 * GIB, 16 * MIB)
        smaller = torrent_peak_staging_requirement(20 * GIB, 16 * MIB)
        self.assertIsNone(choose_fitting([("large-next", too_large)], remaining, 1))
        self.assertEqual(choose_fitting([("small-next", smaller)], remaining, 1), "small-next")

    def test_released_capacity_admits_waiting_file_after_cleanup(self):
        capacity = 100 * GIB
        first = torrent_peak_staging_requirement(70 * GIB, 16 * MIB)
        second = torrent_peak_staging_requirement(20 * GIB, 16 * MIB)
        waiting = torrent_peak_staging_requirement(20 * GIB, 16 * MIB)
        available = capacity - reservation_bytes(first) - reservation_bytes(second)
        self.assertIsNone(choose_fitting([("waiting", waiting)], available, 2))
        after_cleanup = available + reservation_bytes(first)
        self.assertEqual(choose_fitting([("waiting", waiting)], after_cleanup, 1), "waiting")

    def test_known_size_admission_has_no_active_file_count_cap(self):
        candidates = [
            (f"file-{index}", torrent_peak_staging_requirement(1 * GIB, 16 * MIB))
            for index in range(12)
        ]
        self.assertEqual(choose_fitting(candidates, 100 * GIB, active_count=256), "file-0")


class TorrentWorkerIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_file_failure_does_not_cancel_sibling_worker(self):
        group_id = "torrent-worker-failure-isolation"
        failed = {"file_index": 0, "status": "downloading"}
        sibling = {"file_index": 1, "status": "downloading"}
        sibling_started = asyncio.Event()
        release_sibling = asyncio.Event()

        async def fail_file():
            raise OSError("injected per-file failure")

        async def continue_sibling():
            sibling_started.set()
            await release_sibling.wait()
            sibling["status"] = "completed"

        first = start_group_member(group_id, failed, fail_file)
        second = start_group_member(group_id, sibling, continue_sibling)
        await asyncio.wait_for(sibling_started.wait(), timeout=1)
        await asyncio.wait_for(first, timeout=1)
        self.assertEqual(failed["status"], "error")
        self.assertFalse(second.done())
        self.assertFalse(second.cancelled())
        release_sibling.set()
        await asyncio.wait_for(second, timeout=1)
        self.assertEqual(sibling["status"], "completed")


if __name__ == "__main__":
    unittest.main()
