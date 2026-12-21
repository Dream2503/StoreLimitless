"""Regression coverage for resumable HTTP source streaming."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from requests import Response

from core.ingestion.http_stream import stream_response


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

    def test_resume_uses_effective_redirect_url_and_preserves_signed_query(self):
        submitted_url = "https://source.example/download?id=42"
        signed_target = (
            "https://bucket.r2.example/object.bin?"
            "X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=abc%2Fdef"
            "&X-Amz-Signature=deadbeef"
        )
        first = _response(200, {"Content-Length": "6"}, [])
        first.url = signed_target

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
            with patch(
                "core.ingestion.http_stream.get", return_value=resumed
            ) as get, patch("core.ingestion.http_stream.thread_sleep"):
                stream_response(first, output, submitted_url)

            self.assertEqual(output.read_bytes(), b"abcdef")
            self.assertEqual(get.call_args.args[0], signed_target)
            self.assertEqual(get.call_args.kwargs["headers"]["Range"], "bytes=3-")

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



if __name__ == "__main__":
    unittest.main()
