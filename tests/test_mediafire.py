Failed to create stream fd: Operation not permitted
Failed to create stream fd: Operation not permitted
Failed to create stream fd: Operation not permitted
"""Regression coverage for MediaFire URL handling and resolver contracts."""

from __future__ import annotations

import unittest

from core.ingestion.mediafire import MediaFireDownload, is_mediafire_url


class MediaFireResolverTests(unittest.TestCase):
    def test_url_classifier_rejects_credentials_and_non_mediafire_hosts(self):
        self.assertTrue(is_mediafire_url(
            "https://www.mediafire.com/file/h0w0yqteveq9ihq/archive.zip/file"
        ))
        self.assertTrue(is_mediafire_url("https://download.mediafire.com/file/archive.zip"))
        self.assertFalse(is_mediafire_url("https://mediafire.com.evil.example/file/x"))
        self.assertFalse(is_mediafire_url("https://user:pass@mediafire.com/file/x"))
        self.assertFalse(is_mediafire_url("file:///tmp/archive.zip"))

    def test_browser_download_contract_preserves_url_session_and_filename(self):
        result = MediaFireDownload(
            url="https://download.mediafire.com/file/archive.zip",
            filename="archive.zip",
            cookie_header="session=browser-cookie",
            referer="https://www.mediafire.com/file/example/archive.zip/file",
        )
        self.assertEqual(result.filename, "archive.zip")
        self.assertEqual(result.cookie_header, "session=browser-cookie")
        self.assertIn("mediafire.com", result.referer)


if __name__ == "__main__":
    unittest.main()
