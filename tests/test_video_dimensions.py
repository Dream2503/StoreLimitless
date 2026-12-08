from __future__ import annotations

import unittest

from core.file_metadata import is_video_media, video_description
from core.metadata_probe import parse_duration, parse_video_dimensions


class VideoDimensionMetadataTests(unittest.TestCase):
    def test_parse_first_valid_video_stream_dimensions(self) -> None:
        data = {
            "streams": [
                {"codec_type": "audio", "width": 0, "height": 0},
                {"codec_type": "video", "width": 1920, "height": 1080},
                {"codec_type": "video", "width": 1280, "height": 720},
            ]
        }
        self.assertEqual(parse_video_dimensions(data), (1920, 1080))

    def test_missing_or_invalid_dimensions_return_none(self) -> None:
        self.assertEqual(parse_video_dimensions({"streams": [{"codec_type": "audio"}]}), (None, None))
        self.assertEqual(
            parse_video_dimensions({"streams": [{"codec_type": "video", "width": 0, "height": 720}]}),
            (None, None),
        )

    def test_video_description_preserves_duration(self) -> None:
        self.assertEqual(video_description(1920, 1080, "02:10:30"), "1920 × 1080 px · 02:10:30")
        self.assertEqual(video_description(3840, 2160), "3840 × 2160 px")
        self.assertEqual(video_description(0, 1080, "02:10:30"), "02:10:30")

    def test_video_detection_uses_extension_and_mime(self) -> None:
        self.assertTrue(is_video_media("movie.mkv", "application/octet-stream"))
        self.assertTrue(is_video_media("movie.bin", "video/mp4"))
        self.assertFalse(is_video_media("song.m4a", "audio/mp4"))

    def test_duration_parser_still_reads_format_duration(self) -> None:
        self.assertEqual(parse_duration({"format": {"duration": "123.5"}}), 123.5)


if __name__ == "__main__":
    unittest.main()
