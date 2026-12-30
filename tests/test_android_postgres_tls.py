from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "storelimitless_android_build", ROOT / "android" / "build_android.py"
)
assert SPEC is not None and SPEC.loader is not None
ANDROID_BUILD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ANDROID_BUILD)


class AndroidVmDatabaseTests(unittest.TestCase):
    def test_android_mobile_config_contains_no_server_credentials(self) -> None:
        self.assertEqual(ANDROID_BUILD.load_environment(), {})

    def test_apk_config_rejects_server_credentials_and_ca_paths(self) -> None:
        assets = {"AndroidManifest.xml", "assets/runtime/mobile-env.json"}
        forbidden = {
            "DATABASE_URL": "postgresql://user:password@127.0.0.1/db",
            "ANDROID_DATABASE_URL": "postgresql://host/db",
            "SECRET_KEY": "server-signing-key",
            "POSTGRES_CA_CERT_FILE": "/private/ca.pem",
            "POSTGRES_CA_CERT_FILE_PATH": "/private/ca.pem",
        }
        for key, value in forbidden.items():
            with self.subTest(key=key), self.assertRaises(SystemExit):
                ANDROID_BUILD.validate_bundled_android_config({key: value}, assets)

    def test_apk_config_rejects_postgres_ca_asset(self) -> None:
        with self.assertRaisesRegex(SystemExit, "must not contain PostgreSQL CA"):
            ANDROID_BUILD.validate_bundled_android_config(
                {},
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

    def test_apk_config_accepts_empty_mobile_config(self) -> None:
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
