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

    def test_bundled_android_config_accepts_database_url_and_secret_key(self) -> None:
        config = {
            "DATABASE_URL": "postgresql://user:password@db.example.test:5432/storelimitless",
            "SECRET_KEY": "s" * 48,
            "DISCORD_TOKEN": "discord-token",
            "DISCORD_FILE_DUMP_IDS": [123456789],
        }
        assets = {
            "AndroidManifest.xml",
            "assets/runtime/mobile-env.json",
            "assets/runtime/build-info.json",
        }
        ANDROID_BUILD.validate_bundled_android_config(config, assets)

    def test_bundled_android_config_rejects_missing_credentials_and_legacy_settings(self) -> None:
        assets = {"assets/runtime/mobile-env.json"}
        with self.assertRaises(SystemExit):
            ANDROID_BUILD.validate_bundled_android_config(
                {"SECRET_KEY": "s" * 48}, assets
            )
        with self.assertRaises(SystemExit):
            ANDROID_BUILD.validate_bundled_android_config(
                {"DATABASE_URL": "postgresql://db/app", "SECRET_KEY": "short"}, assets
            )
        with self.assertRaises(SystemExit):
            ANDROID_BUILD.validate_bundled_android_config(
                {
                    "DATABASE_URL": "postgresql://db/app",
                    "SECRET_KEY": "s" * 48,
                    "ANDROID_DATABASE_URL": "postgresql://legacy/db",
                },
                assets,
            )
        with self.assertRaises(SystemExit):
            ANDROID_BUILD.validate_bundled_android_config(
                {"DATABASE_URL": "postgresql://db/app", "SECRET_KEY": "s" * 48},
                assets | {"assets/runtime/postgres-ca.crt"},
            )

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
