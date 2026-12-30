from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.database.pg8000_adapter import AndroidPostgresPool

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "storelimitless_android_build", ROOT / "android" / "build_android.py"
)
assert SPEC is not None and SPEC.loader is not None
ANDROID_BUILD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ANDROID_BUILD)





class _FakeRawPostgresSocket:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def settimeout(self, _timeout):
        pass

    def sendall(self, _payload):
        pass

    def recv(self, _size):
        return b"S"


class _FakeTlsSocket:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def getpeercert(self, binary_form=False):
        return b"certificate"


class _FakeSslContext:
    def __init__(self):
        self.check_hostname = None
        self.verify_mode = None

    def wrap_socket(self, _sock, server_hostname=None):
        self.server_hostname = server_hostname
        return _FakeTlsSocket()


class AndroidVmDatabaseTests(unittest.TestCase):
    def test_sslmode_require_accepts_vm_public_ip_without_hostname_match(self) -> None:
        context = _FakeSslContext()
        with (
            patch.object(ANDROID_BUILD.socket, "create_connection", return_value=_FakeRawPostgresSocket()),
            patch.object(ANDROID_BUILD.ssl, "create_default_context", return_value=context),
        ):
            ANDROID_BUILD.verify_android_postgres_tls(
                "postgresql://app:secret@129.203.43.21:5432/storelimitless?sslmode=require"
            )
        self.assertFalse(context.check_hostname)
        self.assertEqual(context.verify_mode, ANDROID_BUILD.ssl.CERT_NONE)
        self.assertEqual(context.server_hostname, "129.203.43.21")

    def test_android_postgres_adapter_allows_self_signed_cert_for_sslmode_require(self) -> None:
        context = _FakeSslContext()
        with patch("backend.database.pg8000_adapter.ssl.create_default_context", return_value=context):
            pool = AndroidPostgresPool(
                "postgresql://app:secret@129.203.43.21:5432/storelimitless?sslmode=require"
            )
        self.assertFalse(context.check_hostname)
        self.assertEqual(context.verify_mode, ANDROID_BUILD.ssl.CERT_NONE)
        self.assertEqual(pool._connect_args["host"], "129.203.43.21")
        self.assertEqual(pool._connect_args["port"], 5432)
        self.assertEqual(pool._connect_args["database"], "storelimitless")

    def test_android_postgres_adapter_verify_full_checks_certificate_hostname(self) -> None:
        context = _FakeSslContext()
        with patch("backend.database.pg8000_adapter.ssl.create_default_context", return_value=context):
            AndroidPostgresPool(
                "postgresql://app:secret@db.example.test:5432/storelimitless?sslmode=verify-full"
            )
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ANDROID_BUILD.ssl.CERT_REQUIRED)

    def test_sslmode_verify_full_keeps_hostname_validation(self) -> None:
        context = _FakeSslContext()
        with (
            patch.object(ANDROID_BUILD.socket, "create_connection", return_value=_FakeRawPostgresSocket()),
            patch.object(ANDROID_BUILD.ssl, "create_default_context", return_value=context),
        ):
            ANDROID_BUILD.verify_android_postgres_tls(
                "postgresql://app:secret@db.example.test:5432/storelimitless?sslmode=verify-full"
            )
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ANDROID_BUILD.ssl.CERT_REQUIRED)

    def test_android_mobile_config_includes_vm_database_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            env_file = Path(temporary) / "env.py"
            env_file.write_text(
                'DATABASE_URL = "postgresql://user:password@db.example.test:5432/storelimitless?sslmode=verify-full"\n'
                'SECRET_KEY = "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"\n'
                'DISCORD_TOKEN = "discord-token"\n'
                'DISCORD_FILE_DUMP_IDS = [123456789]\n',
                encoding="utf-8",
            )
            with patch.object(ANDROID_BUILD, "ENV_FILE", env_file):
                config = ANDROID_BUILD.load_environment()
            self.assertIn("DATABASE_URL", config)
            self.assertIn("SECRET_KEY", config)

    def test_apk_config_rejects_legacy_database_settings_and_ca_paths(self) -> None:
        assets = {"AndroidManifest.xml", "assets/runtime/mobile-env.json"}
        valid = {
            "DATABASE_URL": "postgresql://user:password@db.example.test:5432/storelimitless?sslmode=verify-full",
            "SECRET_KEY": "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss",
        }
        for key, value in {
            "ANDROID_DATABASE_URL": "postgresql://host/db",
            "POSTGRES_CA_CERT_FILE": "/private/ca.pem",
            "POSTGRES_CA_CERT_FILE_PATH": "/private/ca.pem",
        }.items():
            with self.subTest(key=key), self.assertRaises(SystemExit):
                ANDROID_BUILD.validate_bundled_android_config({**valid, key: value}, assets)

    def test_apk_config_rejects_postgres_ca_asset(self) -> None:
        valid = {
            "DATABASE_URL": "postgresql://user:password@db.example.test:5432/storelimitless?sslmode=verify-full",
            "SECRET_KEY": "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss",
        }
        with self.assertRaisesRegex(SystemExit, "must not contain PostgreSQL CA"):
            ANDROID_BUILD.validate_bundled_android_config(
                valid,
                {"assets/runtime/mobile-env.json", "assets/runtime/postgres-ca.crt"},
            )

    def test_android_fingerprint_ignores_local_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            local_env = root / "core" / "utils" / "env.py"
            local_env.parent.mkdir(parents=True)
            local_env.write_text('DATABASE_URL = "postgresql://first-secret@localhost/db"\n', encoding="utf-8")
            with patch.object(ANDROID_BUILD, "ROOT", root):
                first = ANDROID_BUILD.fingerprint_sources([root / "core"])
                local_env.write_text('DATABASE_URL = "postgresql://second-secret@localhost/db"\n', encoding="utf-8")
                second = ANDROID_BUILD.fingerprint_sources([root / "core"])
            self.assertEqual(first, second)

    def test_apk_config_rejects_empty_mobile_config(self) -> None:
        with self.assertRaisesRegex(SystemExit, "missing its bundled PostgreSQL DATABASE_URL"):
            ANDROID_BUILD.validate_bundled_android_config(
                {},
                {"AndroidManifest.xml", "assets/runtime/mobile-env.json"},
            )

    def test_write_build_info_does_not_reference_removed_postgres_ca_asset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_path = root / "mobile-env.json"
            build_info_path = root / "build-info.json"
            config_path.write_text("{}", encoding="utf-8")
            with (
                patch.object(ANDROID_BUILD, "GENERATED_CONFIG", config_path),
                patch.object(ANDROID_BUILD, "GENERATED_BUILD_INFO", build_info_path),
                patch.object(ANDROID_BUILD, "fingerprint_sources", return_value="a" * 64),
            ):
                info = ANDROID_BUILD.write_build_info(123, "0.1.0")
            self.assertEqual(info["runtimeConfigFingerprint"], "a" * 64)
            self.assertTrue(build_info_path.is_file())


if __name__ == "__main__":
    unittest.main()
