"""Regression tests for initial direct HTTP connection retries."""
from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import sys
import unittest
from unittest.mock import patch

from requests.exceptions import ConnectionError

# Import-time placeholders only: this test does not connect to a production DB.
env = ModuleType("core.utils.env")
env.GOOGLE_API_KEY = ""
env.SECRET_KEY = ""
env.JWT_SECRET = ""
env.APP_SECRET = ""
env.TOKEN_SECRET = ""
env.JWT_ALGORITHM = "HS256"
env.JWT_SECRET_KEY = ""
env.APP_SECRET_KEY = ""
env.ENCRYPTION_KEY = ""
env.CLOUDFLARE_TUNNEL_SECRET = ""
env.CLOUD_TOKEN = ""
env.IS_ANDROID = False
env.TRANSFER_PATH = "/tmp/storelimitless-test"
env.DISCORD_TOKEN = ""
env.DISCORD_FILE_DUMP_IDS = ()
env.DATABASE_URL = ""
connection = ModuleType("backend.database.connection")
connection.POOL = object()
connection.UserDict = dict
connection.DirectoryDict = dict
connection.FileDict = dict
sys.modules.setdefault("core.utils.env", env)
sys.modules.setdefault("backend.database.connection", connection)

from core.ingestion.download import download_unprocessed_link


class InitialHTTPConnectionRetryTests(unittest.TestCase):
    def test_tls_handshake_reset_retries_redirect_request_before_response(self):
        class FakeResponse:
            ok = True
            status_code = 200
            url = "https://download.example/file.bin"
            headers = {"Content-Length": "3", "Content-Type": "application/octet-stream"}
            reason = "OK"
            def close(self):
                pass

        class FakeStream:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *_args):
                return False
            async def aclose(self):
                return None
            def __aiter__(self):
                async def values():
                    yield SimpleNamespace(name="file.bin")
                return values()

        async def exercise():
            calls = []
            async def no_delay(_seconds):
                await asyncio.sleep(0)
            def fake_get(*_args, **_kwargs):
                calls.append(1)
                if len(calls) < 3:
                    raise ConnectionError("TLS peer reset during handshake")
                return FakeResponse()

            file = SimpleNamespace(
                name="file.bin", username="tester", size=0,
                type="application/octet-stream", description=None,
                modified_at=None,
            )
            with TemporaryDirectory() as directory:
                with patch("core.ingestion.download.get", side_effect=fake_get), \
                     patch("core.ingestion.download.sleep", side_effect=no_delay), \
                     patch("core.ingestion.download.Progress", side_effect=lambda *args: SimpleNamespace(
                         message="", download_active=False, download_total=0,
                         name="file.bin", total=3,
                     )), \
                     patch("core.transfer.file_upload", return_value=FakeStream()), \
                     patch("core.ingestion.download.run_staging_thread"), \
                     patch("core.ingestion.download.rmtree"):
                    async for _ in download_unprocessed_link(
                        file, "https://download.example/file.bin",
                        queue_slot_held=True, staging_directory=Path(directory),
                    ):
                        pass
            self.assertEqual(len(calls), 3)

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
