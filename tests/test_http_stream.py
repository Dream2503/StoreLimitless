"""Regression coverage for resumable HTTP source streaming."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from requests import Response

from core.ingestion.http_stream import stream_response
from core.ingestion.download import download_unprocessed_link
from core.ingestion.download import download_unprocessed_link


def _response(status: int, headers: dict[str, str], chunks):
    response = Response()
    response.status_code = status
    response.url = "https://download.example/file.bin"
    response.raw = Mock()
    response.headers.update(headers)

    def iter_content(chunk_size=1024 * 1024):
        yield from chunks

    response.iter_content = iter_content
    return response


class HTTPStreamResumeTests(unittest.TestCase):
    def test_connection_reset_midstream_resumes_from_exact_written_offset(self):
        first = _response(200, {"Content-Length": "6"}, [b"abc"])
        def interrupted(chunk_size=1024 * 1024):
            yield b"abc"
            raise ConnectionResetError(104, "Connection reset by peer")

        first.iter_content = interrupted
        resumed = _response(
            206,
            {"Content-Length": "3", "Content-Range": "bytes 3-5/6"},
            [b"def"],
        )

        with TemporaryDirectory() as directory:
            output = Path(directory) / "file.bin"
            with patch("core.ingestion.http_stream.get", return_value=resumed) as get, patch("core.ingestion.http_stream.thread_sleep"):
                stream_response(first, output, "https://download.example/file.bin")

            self.assertEqual(output.read_bytes(), b"abcdef")
            self.assertEqual(get.call_count, 1)
            self.assertEqual(
                get.call_args.kwargs["headers"]["Range"],
                "bytes=3-",
            )

    def test_connection_reset_before_response_retries_without_range(self):
        first = _response(200, {"Content-Length": "3"}, [])
        first.iter_content = lambda chunk_size=1024 * 1024: (_ for _ in ()).throw(
            ConnectionResetError(104, "Connection reset by peer")
        )
        response = _response(200, {"Content-Length": "3"}, [b"abc"])
        with TemporaryDirectory() as directory:
            output = Path(directory) / "file.bin"
            with patch("core.ingestion.http_stream.get", return_value=response) as get, patch("core.ingestion.http_stream.thread_sleep"):
                stream_response(first, output, "https://download.example/file.bin")
            self.assertEqual(output.read_bytes(), b"abc")
            self.assertEqual(get.call_count, 1)
            self.assertNotIn("Range", get.call_args.kwargs["headers"])

    def test_initial_download_retries_tls_connection_reset_before_response(self):
        class FakeFile:
            name = "file.bin"
            username = "tester"
            size = 0
            type = "application/octet-stream"
            description = None
            modified_at = None

        class FakeProgress:
            def __init__(self, *args):
                self.message = ""
                self.download_active = False
                self.download_total = 0

        class FakeResponse:
            ok = True
            status_code = 200
            url = "https://download.example/file.bin"
            headers = {"Content-Length": "3", "Content-Type": "application/octet-stream"}
            reason = "OK"

            def close(self):
                pass

        class FakeUploadStream:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            def __aiter__(self):
                async def values():
                    yield FakeProgress("file.bin", "Uploading", 3)
                return values()

        async def exercise():
            calls = []

            def fake_get(*_args, **_kwargs):
                calls.append(len(calls) + 1)
                if len(calls) < 3:
                    from requests.exceptions import ConnectionError
                    raise ConnectionError("TLS peer reset during handshake")
                return FakeResponse()

            def fake_file_upload(*_args, **_kwargs):
                return FakeUploadStream()

            with TemporaryDirectory() as directory, \\
                 patch("core.ingestion.download.get", side_effect=fake_get), \\
                 patch("core.ingestion.download.sleep", new=lambda _delay: asyncio.sleep(0)), \\
                 patch("core.ingestion.download.Progress", FakeProgress), \\
                 patch("core.transfer.file_upload", side_effect=fake_file_upload), \\
                 patch("core.ingestion.download.run_staging_thread"), \\
                 patch("core.ingestion.download.rmtree"):
                file = FakeFile()
                async for _ in download_unprocessed_link(
                    file,
                    "https://download.example/file.bin",
                    queue_slot_held=True,
                    staging_directory=Path(directory),
                ):
                    pass
            self.assertEqual(len(calls), 3)

        import asyncio
        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
