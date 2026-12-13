"""Regression tests for public MediaFire file link resolution."""
from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from core.ingestion.mediafire import is_mediafire_url, resolve_mediafire_download


class MediaFireResolverTests(unittest.TestCase):
    def test_recognizes_public_mediafire_file_links(self):
        self.assertTrue(is_mediafire_url(
            "https://www.mediafire.com/file/h0w0yqteveq9ihq/archive.zip/file?action=check"
        ))
        self.assertTrue(is_mediafire_url("https://mfi.re/abc123"))
        self.assertFalse(is_mediafire_url("https://mediafire.example/file/abc123/file"))
        self.assertFalse(is_mediafire_url("file:///tmp/archive.zip"))

    def test_extracts_and_validates_mediafire_download_target(self):
        page = Mock(ok=True, status_code=200, url="https://www.mediafire.com/file/abc123/archive.zip/file",
                    headers={"Content-Type": "text/html"}, text=(
                        '<title>archive.zip - MediaFire</title>'
                        '<a href="https://download123.mediafire.com/download/abc/archive.zip">Download</a>'
                    ))
        page.close = Mock()
        probe = Mock(ok=True, status_code=200, url="https://download123.mediafire.com/archive.zip",
                     headers={"Content-Type": "application/zip", "Content-Length": "1234",
                              "Content-Disposition": 'attachment; filename="archive.zip"'})
        probe.close = Mock()
        with patch("core.ingestion.mediafire.get", side_effect=[page, probe]), \
             patch("core.ingestion.mediafire.validate_public_url"):
            result = resolve_mediafire_download(
                "https://www.mediafire.com/file/h0w0yqteveq9ihq/archive.zip/file?action=check"
            )
        self.assertEqual(result, ("https://download123.mediafire.com/archive.zip", "archive.zip", 1234))
        page.close.assert_called_once()
        probe.close.assert_called_once()

    def test_rejects_captcha_and_private_resolver_candidate(self):
        page = Mock(ok=True, status_code=200, url="https://www.mediafire.com/file/h0w0yqteveq9ihq/file",
                    headers={"Content-Type": "text/html"}, text="<html>reCAPTCHA verify you are human</html>")
        page.close = Mock()
        with patch("core.ingestion.mediafire.get", return_value=page), \
             patch("core.ingestion.mediafire.validate_public_url"):
            with self.assertRaisesRegex(PermissionError, "CAPTCHA"):
                resolve_mediafire_download("https://www.mediafire.com/file/abc123/file")

    def test_rejects_non_mediafire_host(self):
        from core.ingestion.mediafire import _validate_file_page
        with self.assertRaisesRegex(ValueError, "MediaFire"):
            _validate_file_page("https://attacker.example/file/abc123/file")


if __name__ == "__main__":
    unittest.main()
