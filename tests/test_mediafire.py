Failed to create stream fd: Operation not permitted
Failed to create stream fd: Operation not permitted
Failed to create stream fd: Operation not permitted
"""Regression coverage for MediaFire browser-download resolution."""

from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from core.ingestion.mediafire import is_mediafire_url, resolve_mediafire_download


class _Download:
    url = "https://download.mediafire.com/file/archive.zip"
    suggested_filename = "archive.zip"


class _Event:
    def __init__(self):
        self.value = asyncio.sleep(0, result=_Download())


class _ExpectDownload:
    async def __aenter__(self):
        return _Event()

    async def __aexit__(self, *_args):
        return False


class _Locator:
    first = None

    def __init__(self):
        self.first = self

    async def count(self):
        return 1

    async def is_visible(self):
        return True

    async def click(self):
        return None


class _Page:
    url = "https://www.mediafire.com/file/example/archive.zip/file"

    def set_default_timeout(self, _value):
        pass

    def set_default_navigation_timeout(self, _value):
        pass

    async def goto(self, _link, **_kwargs):
        return types.SimpleNamespace(status=200)

    def locator(self, _selector):
        return _Locator()

    def expect_download(self, **_kwargs):
        return _ExpectDownload()


class _Context:
    def __init__(self):
        self.route_handler = None

    async def route(self, _pattern, handler):
        self.route_handler = handler

    async def new_page(self):
        return _Page()

    async def cookies(self, _url):
        return [{"name": "session", "value": "browser-cookie"}]


class _Browser:
    def __init__(self):
        self.context = _Context()

    async def new_context(self, **_kwargs):
        return self.context

    async def close(self):
        pass


class _Chromium:
    async def launch(self, **_kwargs):
        return _Browser()


class _Playwright:
    chromium = _Chromium()

    async def stop(self):
        pass


class _PlaywrightManager:
    async def start(self):
        return _Playwright()


class MediaFireResolverTests(unittest.IsolatedAsyncioTestCase):
    def test_url_classifier_rejects_credentials_and_non_mediafire_hosts(self):
        self.assertTrue(is_mediafire_url(
            "https://www.mediafire.com/file/h0w0yqteveq9ihq/archive.zip/file"
        ))
        self.assertTrue(is_mediafire_url("https://download.mediafire.com/file/archive.zip"))
        self.assertFalse(is_mediafire_url("https://mediafire.com.evil.example/file/x"))
        self.assertFalse(is_mediafire_url("https://user:pass@mediafire.com/file/x"))
        self.assertFalse(is_mediafire_url("file:///tmp/archive.zip"))

    async def test_resolver_captures_browser_url_filename_cookies_and_referer(self):
        api = types.ModuleType("playwright.async_api")
        api.async_playwright = lambda: _PlaywrightManager()
        api.TimeoutError = TimeoutError
        playwright = types.ModuleType("playwright")
        playwright.async_api = api
        with patch.dict(sys.modules, {"playwright": playwright, "playwright.async_api": api}), \
             patch("core.ingestion.mediafire.ensure_playwright_chromium", return_value=Path("/tmp/chromium")), \
             patch("core.ingestion.mediafire.validate_public_url") as validate:
            result = await resolve_mediafire_download(
                "https://www.mediafire.com/file/example/archive.zip/file"
            )

        self.assertEqual(result.url, _Download.url)
        self.assertEqual(result.filename, "archive.zip")
        self.assertEqual(result.cookie_header, "session=browser-cookie")
        self.assertIn("mediafire.com", result.referer)
        validate.assert_any_call(_Download.url)


if __name__ == "__main__":
    unittest.main()
