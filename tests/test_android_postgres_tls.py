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


class AndroidRuntimeConfigTests(unittest.TestCase):
    def test_android_config_excludes_server_only_database_credentials(self) -> None:
        source = '''
DATABASE_URL = "postgresql://private:password@localhost/storelimitless"
ANDROID_DATABASE_URL = "postgresql://private:password@db.example.test/storelimitless"
SECRET_KEY = "server-signing-key"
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
        self.assertEqual(config["GOOGLE_API_KEY"], "google-key")
        self.assertEqual(config["DISCORD_TOKEN"], "discord-token")
        self.assertEqual(config["DISCORD_FILE_DUMP_IDS"], [123456789])
        forbidden = {"DATABASE_URL", "ANDROID_DATABASE_URL", "SECRET_KEY", "POSTGRES_CA_CERT_FILE"}
        self.assertTrue(forbidden.isdisjoint(config))

    def test_write_build_info_does_not_reference_removed_postgres_ca_asset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_path = root / "mobile-env.json"
            build_info_path = root / "build-info.json"
            config_path.write_text('{"DISCORD_TOKEN": "redacted"}', encoding="utf-8")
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
            env.write_text('DATABASE_URL = "postgresql://db/app"\nSECRET_KEY = "key"\n', encoding="utf-8")
            with patch.object(ANDROID_BUILD, "ENV_FILE", env):
                with self.assertRaises(SystemExit):
                    ANDROID_BUILD.load_environment()

    def test_android_config_rejects_duplicate_dump_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            env = Path(temporary) / "env.py"
            env.write_text('DISCORD_TOKEN = "token"\nDISCORD_FILE_DUMP_IDS = [123, 123]\n', encoding="utf-8")
            with patch.object(ANDROID_BUILD, "ENV_FILE", env):
                with self.assertRaises(SystemExit):
                    ANDROID_BUILD.load_environment()


if __name__ == "__main__":
    unittest.main()
