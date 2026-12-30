from __future__ import annotations

import importlib.util
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "storelimitless_android_build",
    ROOT / "android" / "build_android.py",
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

    def load_verify_locations(self, **_kwargs) -> None:
        return None

    def wrap_socket(self, _raw_socket, server_hostname: str):
        self.server_hostname = server_hostname
        return FakeTlsSocket()


class AndroidPostgresTlsTests(unittest.TestCase):
    def test_private_ca_path_is_resolved_and_removed_from_runtime_config(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ca_file = root / "certs" / "vm-postgres-ca.pem"
            ca_file.parent.mkdir()
            ca_file.write_text(
                "-----BEGIN CERTIFICATE-----\nTEST-CA\n-----END CERTIFICATE-----\n",
                encoding="ascii",
            )
            context = Mock()
            config = {"POSTGRES_CA_CERT_FILE": "certs/vm-postgres-ca.pem"}

            with (
                patch.object(ANDROID_BUILD, "ROOT", root),
                patch.dict(os.environ, {"STORELIMITLESS_POSTGRES_CA_FILE": ""}),
                patch.object(ANDROID_BUILD.ssl, "create_default_context", return_value=context),
            ):
                resolved = ANDROID_BUILD.resolve_postgres_ca_certificate(config)

            self.assertEqual(resolved, ca_file.resolve())
            self.assertNotIn("POSTGRES_CA_CERT_FILE", config)
            context.load_verify_locations.assert_called_once()

    def test_missing_explicit_ca_path_fails_instead_of_building_bad_apk(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = {"POSTGRES_CA_CERT_FILE": "missing/vm-postgres-ca.pem"}
            with (
                patch.object(ANDROID_BUILD, "ROOT", Path(temporary)),
                patch.dict(os.environ, {"STORELIMITLESS_POSTGRES_CA_FILE": ""}),
            ):
                with self.assertRaises(SystemExit):
                    ANDROID_BUILD.resolve_postgres_ca_certificate(config)

    def test_publicly_trusted_database_needs_no_custom_ca_asset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = {"POSTGRES_CA_CERT_FILE": ""}
            with (
                patch.object(ANDROID_BUILD, "ROOT", Path(temporary)),
                patch.dict(os.environ, {"STORELIMITLESS_POSTGRES_CA_FILE": ""}),
            ):
                self.assertIsNone(ANDROID_BUILD.resolve_postgres_ca_certificate(config))

    def test_tls_preflight_uses_postgresql_sslrequest_and_hostname_verification(self) -> None:
        raw_socket = FakePostgresSocket()
        ssl_context = FakeSslContext()
        with (
            patch.object(ANDROID_BUILD.socket, "create_connection", return_value=raw_socket) as connect,
            patch.object(ANDROID_BUILD.ssl, "create_default_context", return_value=ssl_context),
        ):
            ANDROID_BUILD.verify_postgres_tls(
                "postgresql://app:secret@db.example.test:5433/storelimitless?sslmode=require",
                None,
            )

        connect.assert_called_once_with(("db.example.test", 5433), timeout=10)
        self.assertEqual(raw_socket.sent, struct.pack("!II", 8, 80877103))
        self.assertEqual(ssl_context.server_hostname, "db.example.test")

    def test_tls_preflight_rejects_disabled_ssl_before_network_access(self) -> None:
        with patch.object(ANDROID_BUILD.socket, "create_connection") as connect:
            with self.assertRaises(SystemExit):
                ANDROID_BUILD.verify_postgres_tls(
                    "postgresql://app:secret@db.example.test/storelimitless?sslmode=disable",
                    None,
                )
        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
