"""Regression coverage for structured file description metadata."""

import unittest

from core.file_metadata import duration_metadata, normalize_description, video_description


class StructuredFileDescriptionTests(unittest.TestCase):
    def test_video_dimensions_and_duration(self):
        self.assertEqual(
            normalize_description("1920 × 1080 px · 00:44:45"),
            {"width": 1920, "height": 1080, "duration_seconds": 2685},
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

    def test_metadata_producers_return_objects(self):
        self.assertEqual(
            video_description(1280, 720, 90.4),
            {"metadata": {"width": 1280, "height": 720, "duration_seconds": 90}},
        )
        self.assertEqual(duration_metadata(9.4, estimated=True), {
            "duration_seconds": 9,
            "duration_estimated": True,
        })


if __name__ == "__main__":
    unittest.main()
