from __future__ import annotations

import importlib.util
import socket
import ssl
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "storelimitless_android_build", ROOT / "android" / "build_android.py"
)
assert SPEC is not None and SPEC.loader is not None
ANDROID_BUILD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ANDROID_BUILD)


class FakePostgresSocket:
    def __init__(self, response: bytes = b"S") -> None:
        self.response = response
        self.sent = b""
        self.timeout = None

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout

    def sendall(self, payload: bytes) -> None:
        self.sent += payload

    def recv(self, _size: int) -> bytes:
        return self.response


class FakeTlsSocket:
    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def getpeercert(self, binary_form: bool = False) -> bytes:
        return b"verified-certificate"


class FakeSslContext:
    def __init__(self) -> None:
        self.server_hostname = None
        self.verify_mode = None
        self.check_hostname = None

    def wrap_socket(self, _raw_socket, server_hostname: str):
        self.server_hostname = server_hostname
        return FakeTlsSocket()


class AndroidPostgresTlsTests(unittest.TestCase):
    def test_android_rejects_loopback_database_addresses(self) -> None:
        for url in (
            "postgresql://user:password@127.0.0.1:5432/storelimitless",
            "postgresql://user:password@localhost:5432/storelimitless",
            "postgresql://user:password@[::1]:5432/storelimitless",
        ):
            with self.subTest(url=url), self.assertRaisesRegex(SystemExit, "phone itself"):
                ANDROID_BUILD.validate_android_database_url(url)

    def test_android_accepts_one_shared_remote_database_url(self) -> None:
        url = "postgresql://user:password@db.example.test:5432/storelimitless?sslmode=verify-full"
        self.assertEqual(
            ANDROID_BUILD.validate_android_database_url(url),
            ("db.example.test", 5432),
        )

    def test_android_requires_tls(self) -> None:
        with self.assertRaisesRegex(SystemExit, "require verified TLS"):
            ANDROID_BUILD.validate_android_database_url(
                "postgresql://user:password@db.example.test/storelimitless?sslmode=disable"
            )

    def test_tls_preflight_uses_postgresql_sslrequest_and_hostname_verification(self) -> None:
        raw_socket = FakePostgresSocket()
        ssl_context = FakeSslContext()
        with (
            patch.object(ANDROID_BUILD.socket, "create_connection", return_value=raw_socket) as connect,
            patch.object(ANDROID_BUILD.ssl, "create_default_context", return_value=ssl_context),
        ):
            ANDROID_BUILD.verify_android_postgres_tls(
                "postgresql://app:secret@db.example.test:5433/storelimitless?sslmode=require"
            )

        connect.assert_called_once_with(("db.example.test", 5433), timeout=10)
        self.assertEqual(raw_socket.sent, struct.pack("!II", 8, 80877103))
        self.assertEqual(ssl_context.server_hostname, "db.example.test")

    def test_tls_preflight_rejects_postgres_without_ssl(self) -> None:
        raw_socket = FakePostgresSocket(response=b"N")
        with (
            patch.object(ANDROID_BUILD.socket, "create_connection", return_value=raw_socket),
            patch.object(ANDROID_BUILD.ssl, "create_default_context", return_value=FakeSslContext()),
            self.assertRaisesRegex(SystemExit, "Could not verify PostgreSQL TLS"),
        ):
            ANDROID_BUILD.verify_android_postgres_tls(
                "postgresql://app:secret@db.example.test/storelimitless"
            )

    def test_android_config_bundles_database_credentials_for_embedded_runtime(self) -> None:
        database_url = "postgresql://private:password@db.example.test:5432/storelimitless"
        secret_key = "s" * 48
        source = f'''
DATABASE_URL = "{database_url}"
SECRET_KEY = "{secret_key}"
ANDROID_DATABASE_URL = "postgresql://legacy.example.test/storelimitless"
POSTGRES_CA_CERT_FILE = "/private/ca.pem"
GOOGLE_API_KEY = "google-key"
DISCORD_TOKEN = "discord-token"
DISCORD_FILE_DUMP_IDS = [123456789]
'''
        with tempfile.TemporaryDirectory() as temporary:
            env = Path(temporary) / "env.py"
            env.write_text(source, encoding="utf-8")
            with patch.object(ANDROID_BUILD, "ENV_FILE", env):
                config = ANDROID_BUILD.load_environment()
        self.assertEqual(config["DATABASE_URL"], database_url)
        self.assertEqual(config["SECRET_KEY"], secret_key)
        self.assertEqual(config["GOOGLE_API_KEY"], "google-key")
        self.assertEqual(config["DISCORD_TOKEN"], "discord-token")
        self.assertEqual(config["DISCORD_FILE_DUMP_IDS"], [123456789])
        self.assertNotIn("ANDROID_DATABASE_URL", config)
        self.assertNotIn("POSTGRES_CA_CERT_FILE", config)

    def test_android_config_requires_database_url_and_secret_key(self) -> None:
        for missing_key in ("DATABASE_URL", "SECRET_KEY"):
            assignments = {
                "DATABASE_URL": 'DATABASE_URL = "postgresql://db.example.test/app"',
                "SECRET_KEY": 'SECRET_KEY = "' + "s" * 48 + '"',
                "DISCORD_TOKEN": 'DISCORD_TOKEN = "discord-token"',
                "DISCORD_FILE_DUMP_IDS": "DISCORD_FILE_DUMP_IDS = [123456789]",
            }
            assignments.pop(missing_key)
            with self.subTest(missing_key=missing_key), tempfile.TemporaryDirectory() as temporary:
                env = Path(temporary) / "env.py"
                env.write_text("\n".join(assignments.values()) + "\n", encoding="utf-8")
                with patch.object(ANDROID_BUILD, "ENV_FILE", env):
                    with self.assertRaises(SystemExit):
                        ANDROID_BUILD.load_environment()

    def test_write_build_info_does_not_reference_removed_postgres_ca_asset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_path = root / "mobile-env.json"
            build_info_path = root / "build-info.json"
            config_path.write_text('{"DATABASE_URL": "redacted"}', encoding="utf-8")
            with (
                patch.object(ANDROID_BUILD, "GENERATED_CONFIG", config_path),
                patch.object(ANDROID_BUILD, "GENERATED_BUILD_INFO", build_info_path),
                patch.object(ANDROID_BUILD, "fingerprint_sources", return_value="a" * 64),
            ):
                info = ANDROID_BUILD.write_build_info(123, "0.1.0")
            self.assertEqual(info["runtimeConfigFingerprint"], "a" * 64)
            self.assertTrue(build_info_path.is_file())

    def test_android_config_requires_discord_fallback_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            env = Path(temporary) / "env.py"
            env.write_text(
                'DATABASE_URL = "postgresql://db/app"\n'
                'SECRET_KEY = "' + "s" * 48 + '"\n',
                encoding="utf-8",
            )
            with patch.object(ANDROID_BUILD, "ENV_FILE", env):
                with self.assertRaises(SystemExit):
                    ANDROID_BUILD.load_environment()

    def test_android_config_rejects_duplicate_dump_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            env = Path(temporary) / "env.py"
            env.write_text(
                'DATABASE_URL = "postgresql://db/app"\n'
                'SECRET_KEY = "' + "s" * 48 + '"\n'
                'DISCORD_TOKEN = "token"\n'
                "DISCORD_FILE_DUMP_IDS = [123, 123]\n",
                encoding="utf-8",
            )
            with patch.object(ANDROID_BUILD, "ENV_FILE", env):
                with self.assertRaises(SystemExit):
                    ANDROID_BUILD.load_environment()


if __name__ == "__main__":
    unittest.main()
