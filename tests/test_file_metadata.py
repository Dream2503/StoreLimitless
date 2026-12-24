"""Regression coverage for structured file description metadata and video part preloading."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.file_metadata import (
    RemoteMetadataReader,
    duration_metadata,
    normalize_description,
    video_description,
)
from core.discord_storage import Discord


class StructuredFileDescriptionTests(unittest.TestCase):
    def test_video_dimensions_and_duration(self):
        self.assertEqual(
            normalize_description("1920 × 1080 px · 00:44:45"),
            {"metadata": {"width": 1920, "height": 1080, "duration_seconds": 2685}},
        )

    def test_single_duration(self):
        self.assertEqual(normalize_description("00:03:35"), {"duration_seconds": 215})

    def test_text_line_count_and_average_width(self):
        self.assertEqual(
            normalize_description("4 lines · ~16 chars/line"),
            {"lines": 4, "average_chars_per_line": 16},
        )

    def test_saved_page_count_and_slides(self):
        self.assertEqual(
            normalize_description("12 pages (saved)"),
            {"pages": 12, "saved": True},
        )
        self.assertEqual(normalize_description("3 slides"), {"slides": 3})

    def test_estimated_duration_is_preserved(self):
        self.assertEqual(
            normalize_description("~00:00:09"),
            {"duration_seconds": 9, "duration_estimated": True},
        )

    def test_image_dimensions_without_duration(self):
        self.assertEqual(
            normalize_description("1024 × 1536 px"),
            {"width": 1024, "height": 1536},
        )

    def test_video_description_uses_metadata_envelope(self):
        self.assertEqual(
            video_description(1280, 720, 90.4),
            {"metadata": {"width": 1280, "height": 720, "duration_seconds": 90}},
        )
        self.assertEqual(duration_metadata(9.4, estimated=True), {
            "duration_seconds": 9,
            "duration_estimated": True,
        })


class VideoMetadataPartPreloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_preloads_only_first_and_last_discord_parts(self):
        file = SimpleNamespace(
            name="sample.mkv",
            type="video/x-matroska",
            size=10,
            links=["part-0", "part-1", "part-2"],
        )
        reader = RemoteMetadataReader(file, asyncio.get_running_loop(), budget=32)
        requested = []

        async def fetch(start, end):
            requested.append((start, end))
            return bytes(range(start, end))

        reader.fetch = AsyncMock(side_effect=fetch)
        with patch.object(Discord, "MAX_SIZE", 4):
            indexes = await reader.preload_video_metadata_parts()

        self.assertEqual(indexes, (0, 2))
        self.assertEqual(requested, [(0, 4), (8, 10)])
        self.assertEqual(reader.part_cache, {0: bytes(range(0, 4)), 2: bytes(range(8, 10))})
        self.assertTrue(reader.preloaded_only)

    async def test_preloaded_reader_does_not_fetch_a_middle_part(self):
        file = SimpleNamespace(name="sample.mkv", type="video/x-matroska", size=10, links=["0", "1", "2"])
        reader = RemoteMetadataReader(file, asyncio.get_running_loop(), budget=32)
        reader.part_size = 4
        reader.part_cache = {0: b"abcd", 2: b"ij"}
        reader.preloaded_only = True

        self.assertEqual(reader.read(4), b"abcd")
        reader.seek(4)
        with self.assertRaises(OSError):
            reader.read(1)


if __name__ == "__main__":
    unittest.main()
