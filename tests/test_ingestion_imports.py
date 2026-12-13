"""Regression tests for ingestion module imports used during API startup."""
from __future__ import annotations

import asyncio
import importlib
import sys
import unittest
from datetime import datetime, timezone
from types import ModuleType
from unittest.mock import patch


class _IngestionEnvSetup:
    """Provide the local-only env module placeholders required by ingestion imports."""

    @classmethod
    def setUpClass(cls):
        env = ModuleType("core.utils.env")
        env.DISCORD_TOKEN = ""
        env.DISCORD_FILE_DUMP_IDS = ()
        env.SECRET_KEY = "test-only-secret-key"
        env.GOOGLE_API_KEY = ""
        env.DATABASE_URL = ""
        connection = ModuleType("backend.database.connection")
        connection.POOL = object()
        connection.UserDict = dict
        connection.DirectoryDict = dict
        connection.FileDict = dict
        replacements = {
            "core.utils.env": env,
            "backend.database.connection": connection,
        }
        missing = object()
        cls._previous_modules = {
            name: sys.modules.get(name, missing) for name in replacements
        }
        sys.modules.update(replacements)

        def restore_test_modules():
            for name, module in cls._previous_modules.items():
                if module is missing:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module

        # Restore only the two patched keys. Restoring the whole sys.modules
        # dictionary can evict legitimate modules imported by these tests.
        cls.addClassCleanup(restore_test_modules)


class IngestionImportRegressionTests(_IngestionEnvSetup, unittest.TestCase):

    def test_directory_ingestion_modules_import(self):
        for module_name in (
            "core.ingestion.http_directory",
            "core.ingestion.http_directory_listing",
            "core.ingestion.youtube_playlist",
        ):
            with self.subTest(module=module_name):
                module = importlib.import_module(module_name)
                self.assertIsNotNone(module)


    def test_file_bulk_lookup_normalizes_null_tags(self):
        from backend.database.models import file as file_module

        row = {
            "id": 17,
            "directory_id": 4,
            "name": "episode.mkv",
            "type": "video/x-matroska",
            "size": 1234,
            "description": None,
            "favorite": False,
            "tags": None,
            "resume_state": {},
            "modified_at": datetime.now(timezone.utc),
            "deleted_at": None,
            "username": "tester",
            "public_slug": "",
            "stored_links": ["channel/message"],
        }

        class FakeConnection:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, *_args, **_kwargs):
                return self

            def fetchall(self):
                return [row.copy()]

            def commit(self):
                return None

        class FakePool:
            def connection(self):
                return FakeConnection()

        with patch.object(file_module, "POOL", FakePool()):
            result = asyncio.run(
                file_module.File.get_many_by_directory_names(
                    "tester", {4: {"episode.mkv"}}
                )
            )

        saved = result[(4, "episode.mkv")]
        self.assertEqual(saved.tags, [])
        self.assertEqual(saved.links, ["channel/message"])

    def test_torrent_directory_helper_is_exported(self):
        from core.ingestion.sources import ensure_torrent_directory

        self.assertTrue(callable(ensure_torrent_directory))


class MediaFireResolutionTests(_IngestionEnvSetup, unittest.TestCase):
    def test_mediafire_share_url_recognition_is_host_and_path_scoped(self):
        from core.ingestion.download import _is_mediafire_share_url

        self.assertTrue(_is_mediafire_share_url(
            "https://www.mediafire.com/file/abcdefgh/example.zip/file"
        ))
        self.assertTrue(_is_mediafire_share_url(
            "https://mediafire.com/view/abcdefgh"
        ))
        self.assertFalse(_is_mediafire_share_url(
            "https://evil.example/file/abcdefgh/example.zip"
        ))
        self.assertFalse(_is_mediafire_share_url(
            "https://www.mediafire.com/folder/abcdefgh"
        ))

    def test_mediafire_download_button_url_is_extracted_and_validated(self):
        from core.ingestion import download as module

        class Page:
            status_code = 200
            url = "https://www.mediafire.com/file/abcdefgh/sample.zip/file"
            text = ('<a id="downloadButton" href="https://download1234.mediafire.com/'
                    'token/abcdefgh/sample.zip">Download</a>')
            def raise_for_status(self):
                return None
            def close(self):
                self.closed = True

        class Response:
            status_code = 200
            url = "https://download1234.mediafire.com/token/abcdefgh/sample.zip"
            ok = True
            def close(self):
                self.closed = True

        page, response = Page(), Response()
        with patch.object(module, "get", side_effect=[page, response]), patch(
            "core.ingestion.public_http.validate_public_url"
        ) as validate:
            direct, result = module._resolve_mediafire_download_url(
                "https://www.mediafire.com/file/abcdefgh/sample.zip/file"
            )
        self.assertIs(result, response)
        self.assertEqual(direct, response.url)
        validate.assert_called_once_with(response.url)
        self.assertTrue(page.closed)

    def test_mediafire_page_without_public_download_link_fails_explicitly(self):
        from core.ingestion import download as module

        class Page:
            status_code = 200
            url = "https://www.mediafire.com/file/abcdefgh/sample.zip/file"
            text = "<html><body>Access denied / CAPTCHA</body></html>"
            def raise_for_status(self):
                return None
            def close(self):
                self.closed = True

        with patch.object(module, "get", return_value=Page()):
            with self.assertRaisesRegex(OSError, "did not provide a public direct-download URL"):
                module._resolve_mediafire_download_url(
                    "https://www.mediafire.com/file/abcdefgh/sample.zip/file"
                )

    def test_mediafire_download_redirect_must_stay_on_delivery_host(self):
        from core.ingestion import download as module

        class Page:
            status_code = 200
            url = "https://www.mediafire.com/file/abcdefgh/sample.zip/file"
            text = ('<a href="https://download1234.mediafire.com/token/file.zip">Download</a>')
            def raise_for_status(self):
                return None
            def close(self):
                self.closed = True

        class Response:
            status_code = 200
            url = "https://attacker.example/file.zip"
            ok = True
            def close(self):
                self.closed = True

        with patch.object(module, "get", side_effect=[Page(), Response()]):
            with self.assertRaisesRegex(ValueError, "redirected outside"):
                module._resolve_mediafire_download_url(
                    "https://www.mediafire.com/file/abcdefgh/sample.zip/file"
                )



class BoundedListingReadTests(_IngestionEnvSetup, unittest.TestCase):
    def test_streaming_decoder_handles_multibyte_characters_across_chunks(self):
        from core.ingestion.http_directory_listing import _read_html

        class Response:
            encoding = "utf-8"
            headers = {}

            def iter_content(self, chunk_size):
                self.chunk_size = chunk_size
                yield b"<a>caf" + bytes((0xC3,))
                yield bytes((0xA9,)) + b"</a>"

        response = Response()
        self.assertEqual(_read_html(response), "<a>café</a>")
        self.assertEqual(response.chunk_size, 64 * 1024)

    def test_listing_limit_is_checked_during_streaming(self):
        from core.ingestion import http_directory_listing as listing

        class Response:
            encoding = "utf-8"
            headers = {}

            def iter_content(self, chunk_size):
                yield b"x" * listing.MAX_LISTING_BYTES
                yield b"x"

        with self.assertRaisesRegex(OSError, "safety limit"):
            listing._read_html(Response())

    def test_anchor_parser_discards_unneeded_attributes(self):
        from core.ingestion.http_directory_listing import _AnchorParser

        parser = _AnchorParser()
        parser.feed(
            '<a href="/movie.mkv" class="file" title="Movie" data-type="file" '
            'download="movie.mkv" style="unused" onclick="unused()">Movie</a>'
        )
        self.assertEqual(parser.links, [{
            "href": "/movie.mkv", "class": "file", "title": "Movie",
            "data-type": "file", "download": "movie.mkv", "text": "Movie",
        }])


class YouTubeAndroidFileScanTests(_IngestionEnvSetup, unittest.TestCase):
    def test_android_scan_selects_exact_video_and_audio_pair(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from core.ingestion.sources import _find_android_youtube_streams

        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio = root / "video.137.mp4", root / "audio.140.m4a"
            video.touch()
            audio.touch()
            (root / "partial.mp4.part").touch()
            self.assertEqual(_find_android_youtube_streams(root), (video, audio))

    def test_android_scan_rejects_ambiguous_streams(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from core.ingestion.sources import _find_android_youtube_streams

        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "one.mp4").touch()
            (root / "two.mp4").touch()
            (root / "audio.m4a").touch()
            with self.assertRaisesRegex(RuntimeError, "exactly one"):
                _find_android_youtube_streams(root)


if __name__ == "__main__":
    unittest.main()
