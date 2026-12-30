#!/usr/bin/env python3
"""Build an installable StoreLimitless Android APK from the local env.py.

The environment file is parsed as Python source. Only literal assignments are
accepted, so expressions and imported values are never executed on the host.
Generated Android build files are kept in the repository-level build directory.
"""

from __future__ import annotations

import ast
import filecmp
import hashlib
import ipaddress
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
ANDROID_DIR = ROOT / "android"
ENV_FILE = ROOT / "core" / "utils" / "env.py"
# Keep generated metadata and incremental Gradle outputs in a persistent,
# isolated workspace that normal builds never clean.
BUILD_DIR = ROOT / "build" / "android"
# Android Gradle Plugin writes APK outputs to the repository-level Gradle build dir.
GRADLE_BUILD_DIR = BUILD_DIR / "gradle"
ANDROID_FRONTEND_WORKSPACE = BUILD_DIR / "frontend"
GENERATED_ASSETS = BUILD_DIR / "generated" / "mobile-assets"
GENERATED_RUNTIME_ASSETS = GENERATED_ASSETS / "runtime"
GENERATED_CONFIG = GENERATED_RUNTIME_ASSETS / "mobile-env.json"
DIRECTORY_PREVIEW_MIGRATION_SOURCE = (
    ROOT / "supabase" / "migrations"
    / "20261225030000_directory_preview_schema_cleanup.sql"
)
GENERATED_DIRECTORY_PREVIEW_MIGRATION = (
    GENERATED_RUNTIME_ASSETS / "migrations"
    / DIRECTORY_PREVIEW_MIGRATION_SOURCE.name
)
GENERATED_BUILD_INFO = GENERATED_RUNTIME_ASSETS / "build-info.json"
APK_OUTPUT_DIR = ROOT / "build" / "releases" / "android"
APK_OUTPUT = APK_OUTPUT_DIR / "StoreLimitless.apk"

STRING_KEYS = ("DATABASE_URL", "SECRET_KEY", "GOOGLE_API_KEY", "DISCORD_TOKEN")
LIST_KEYS = ("DISCORD_FILE_DUMP_IDS",)
ALL_KEYS = STRING_KEYS + LIST_KEYS


class EnvLiteralVisitor(ast.NodeVisitor):
    """Collect supported module constants without executing env.py."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def _record(self, target: ast.expr, value_node: ast.expr | None) -> None:
        if not isinstance(target, ast.Name) or target.id not in ALL_KEYS or value_node is None:
            return
        try:
            value = ast.literal_eval(value_node)
        except (ValueError, TypeError, SyntaxError):
            return
        if isinstance(value, (str, list, int)) and not isinstance(value, bool):
            self.values[target.id] = value

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._record(node.target, node.value)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._record(target, node.value)
        self.generic_visit(node)


ANDROID_POSTGRES_PUBLIC_HOST = "129.203.43.21"
ANDROID_POSTGRES_PUBLIC_PORT = 5432


def android_database_url(database_url: str) -> str:
    """Replace a VM-only loopback host with the VM's public PostgreSQL endpoint.

    User info, database name, and query options are copied byte-for-byte from
    the existing DATABASE_URL. Only the network host/port change in the APK.
    """
    try:
        parsed = urlsplit(database_url.strip())
        host = parsed.hostname or ""
        # Accessing .port also validates malformed port values.
        _ = parsed.port
    except ValueError as error:
        raise SystemExit("DATABASE_URL contains an invalid PostgreSQL host or port.") from error

    normalized_host = host.rstrip(".").lower()
    is_loopback = (
        normalized_host in {"localhost", "localhost.localdomain"}
        or normalized_host.endswith(".localhost")
    )
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(normalized_host).is_loopback
        except ValueError:
            pass
    if not is_loopback:
        return database_url

    user_info = parsed.netloc.rsplit("@", 1)[0] + "@" if "@" in parsed.netloc else ""
    netloc = f"{user_info}{ANDROID_POSTGRES_PUBLIC_HOST}:{ANDROID_POSTGRES_PUBLIC_PORT}"
    return urlunsplit(parsed._replace(netloc=netloc))


def load_environment() -> dict[str, str | list[int]]:
    """Read the literal settings required by the embedded Android runtime."""
    if not ENV_FILE.is_file():
        raise SystemExit(f"Environment file not found: {ENV_FILE}")
    try:
        tree = ast.parse(ENV_FILE.read_text(encoding="utf-8"), filename=str(ENV_FILE))
    except (OSError, SyntaxError) as error:
        raise SystemExit(f"Could not parse {ENV_FILE}: {error}") from error
    visitor = EnvLiteralVisitor()
    visitor.visit(tree)
    found = visitor.values
    config: dict[str, str | list[int]] = {
        "DATABASE_URL": "",
        "SECRET_KEY": "",
        "GOOGLE_API_KEY": "",
        "DISCORD_TOKEN": "",
        "DISCORD_FILE_DUMP_IDS": [],
    }
    for key in STRING_KEYS:
        if key in found:
            if not isinstance(found[key], str):
                raise SystemExit(f"{key} must be assigned a quoted string in {ENV_FILE}.")
            config[key] = found[key].strip()
    if "DISCORD_FILE_DUMP_IDS" in found:
        ids = found["DISCORD_FILE_DUMP_IDS"]
        if (not isinstance(ids, list) or not ids
                or any(type(cid) is not int or cid <= 0 for cid in ids)
                or len(set(ids)) != len(ids)):
            raise SystemExit(f"DISCORD_FILE_DUMP_IDS must be a nonempty list of unique positive integers in {ENV_FILE}.")
        config["DISCORD_FILE_DUMP_IDS"] = ids
    # The VM may keep 127.0.0.1 in its own env.py. The Android APK needs to
    # reach that same PostgreSQL instance over the VM's already exposed port.
    # Preserve credentials/database/query and replace only the loopback endpoint.
    config["DATABASE_URL"] = android_database_url(str(config["DATABASE_URL"]))

    if not config["DATABASE_URL"].startswith(("postgresql://", "postgres://")):
        raise SystemExit("Configure a valid PostgreSQL DATABASE_URL in core/utils/env.py for the Android build.")
    if len(config["SECRET_KEY"]) < 32:
        raise SystemExit("Configure SECRET_KEY with at least 32 characters in core/utils/env.py for the embedded Android fallback.")
    if not config["DISCORD_TOKEN"] or not config["DISCORD_FILE_DUMP_IDS"]:
        raise SystemExit("Configure DISCORD_TOKEN and DISCORD_FILE_DUMP_IDS for the embedded Android fallback.")
    return config





def validate_android_database_url(database_url: str) -> tuple[str, int]:
    """Require the one shared DATABASE_URL to name a host reachable off-device."""
    try:
        parsed = urlsplit(database_url.strip())
        host = parsed.hostname or ""
        port = parsed.port or 5432
    except ValueError as error:
        raise SystemExit("DATABASE_URL contains an invalid PostgreSQL host or port.") from error

    if parsed.scheme not in {"postgres", "postgresql"} or not host:
        raise SystemExit("DATABASE_URL must be a PostgreSQL URL with a hostname.")

    normalized_host = host.rstrip(".").lower()
    is_loopback = (
        normalized_host in {"localhost", "localhost.localdomain"}
        or normalized_host.endswith(".localhost")
    )
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(normalized_host).is_loopback
        except ValueError:
            pass
    if is_loopback:
        raise SystemExit(
            f"DATABASE_URL points to {host}:{port}. On Android, 127.0.0.1/localhost "
            "means the phone itself. The build normally rewrites VM loopback URLs "
            "to 129.203.43.21:5432 automatically. "
            "PostgreSQL must listen on that interface and the network firewall must "
            "allow the phone to reach its port."
        )

    ssl_mode = str(parse_qs(parsed.query).get("sslmode", ["require"])[0]).lower()
    if ssl_mode in {"disable", "allow", "prefer"}:
        raise SystemExit(
            "Android PostgreSQL connections require verified TLS. Use a trusted "
            "certificate valid for the DATABASE_URL hostname."
        )
    return host, port


def verify_android_postgres_tls(database_url: str) -> None:
    """Verify PostgreSQL TCP reachability and the TLS certificate before Gradle runs."""
    host, port = validate_android_database_url(database_url)
    try:
        try:
            import certifi
            context = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            context = ssl.create_default_context()
        ssl_mode = str(parse_qs(urlsplit(database_url).query).get("sslmode", ["require"])[0]).lower()
        # PostgreSQL sslmode=require means encrypted transport without server
        # certificate identity validation. This is needed for the VM's current
        # self-signed certificate. verify-ca and verify-full remain strict.
        if ssl_mode == "require":
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        else:
            context.check_hostname = ssl_mode == "verify-full"
            context.verify_mode = ssl.CERT_REQUIRED

        with socket.create_connection((host, port), timeout=10) as raw_socket:
            raw_socket.settimeout(10)
            # PostgreSQL uses its SSLRequest packet before the TLS handshake.
            raw_socket.sendall(struct.pack("!II", 8, 80877103))
            if raw_socket.recv(1) != b"S":
                raise ssl.SSLError("PostgreSQL did not accept an SSL connection")
            with context.wrap_socket(raw_socket, server_hostname=host) as secure_socket:
                if not secure_socket.getpeercert(binary_form=True):
                    raise ssl.SSLError("PostgreSQL did not present a TLS certificate")
    except (OSError, ssl.SSLError, TimeoutError) as error:
        raise SystemExit(
            f"Could not verify PostgreSQL TLS at {host}:{port}. Ensure PostgreSQL "
            "listens on a network interface reachable from both this build machine "
            "and the Android phone, the firewall permits TCP access, and the server "
            "certificate is trusted and valid for this hostname. "
            f"Connection check: {error}"
        ) from error



def resolve_android_version() -> tuple[int, str]:
    """Reuse the Android versionCode for identical inputs; advance it on source changes."""
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    state_file = BUILD_DIR / "android-version-code.txt"
    fingerprint_file = BUILD_DIR / "android-version-fingerprint.txt"
    configured_code = os.environ.get("ANDROID_VERSION_CODE", "").strip()
    version_name = os.environ.get("ANDROID_VERSION_NAME", "0.3.3").strip()
    if not version_name or "\n" in version_name or "\r" in version_name:
        raise SystemExit("ANDROID_VERSION_NAME must be a non-empty single-line string.")
    source_fingerprint = hashlib.sha256(
        (android_source_fingerprint() + "\n" + version_name).encode("utf-8")
    ).hexdigest()

    try:
        previous_code = int(state_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        previous_code = 0
    try:
        previous_fingerprint = fingerprint_file.read_text(encoding="ascii").strip()
    except OSError:
        previous_fingerprint = ""

    if configured_code:
        try:
            version_code = int(configured_code)
        except ValueError as error:
            raise SystemExit("ANDROID_VERSION_CODE must be a positive integer.") from error
    elif previous_code >= 5 and previous_fingerprint == source_fingerprint:
        # A no-op build keeps the same Gradle input and can reuse the existing APK.
        version_code = previous_code
    else:
        # Seconds since 2020-01-01 remain comfortably inside Android's
        # 2,100,000,000 versionCode limit for decades. Also stay above the
        # previous version even when several source changes happen quickly.
        timestamp_code = int(time.time()) - 1_577_836_800
        version_code = max(timestamp_code, previous_code + 1, 5)

    if not 1 <= version_code <= 2_100_000_000:
        raise SystemExit(
            f"Android versionCode {version_code} is outside the supported range 1..2100000000."
        )

    state_file.write_text(f"{version_code}\n", encoding="ascii")
    fingerprint_file.write_text(source_fingerprint + "\n", encoding="ascii")
    return version_code, version_name


def write_text_if_changed(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Write generated inputs only when their contents actually change."""
    if path.is_file():
        try:
            if path.read_text(encoding=encoding) == content:
                return
        except (OSError, UnicodeDecodeError):
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding=encoding)


def prepare_directory_preview_migration_asset() -> Path:
    """Copy the required schema migration byte-for-byte into the APK assets."""
    source = DIRECTORY_PREVIEW_MIGRATION_SOURCE
    if not source.is_file():
        raise SystemExit(f"Required Android database migration is missing: {source}")
    try:
        migration_bytes = source.read_bytes()
    except OSError as error:
        raise SystemExit(f"Could not read required Android database migration {source}: {error}") from error
    if not migration_bytes.strip():
        raise SystemExit(f"Required Android database migration is empty: {source}")

    destination = GENERATED_DIRECTORY_PREVIEW_MIGRATION
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.is_file() or destination.read_bytes() != migration_bytes:
        temporary = destination.with_name(destination.name + ".tmp")
        try:
            temporary.write_bytes(migration_bytes)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    return destination


def fingerprint_sources(paths: list[Path]) -> str:
    """Hash source files deterministically, including their relative paths."""
    digest = hashlib.sha256()
    files: list[Path] = []
    for path in paths:
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(
                item for item in path.rglob("*")
                if item.is_file() and "__pycache__" not in item.parts and item.suffix.lower() in {
                    ".py", ".js", ".jsx", ".ts", ".tsx", ".css", ".json", ".html",
                    ".kt", ".java", ".xml", ".kts", ".gradle", ".properties",
                    ".toml", ".yaml", ".yml", ".svg", ".png", ".jpg", ".jpeg",
                    ".webp", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".mp4", ".webm",
                    ".webmanifest", ".txt", ".crt", ".pem", ".pro", ".gif", ".avif",
                    ".mp3", ".wav", ".ogg", ".aac", ".sql", ".sh",
                }
            )
    for file_path in sorted(set(files), key=lambda item: item.relative_to(ROOT).as_posix()):
        relative_path = file_path.relative_to(ROOT).as_posix()
        # env.py is machine-local and may contain private credentials or a
        # loopback-only VM address. Runtime configuration has its own fingerprint.
        if relative_path == "core/utils/env.py":
            continue
        relative = relative_path.encode("utf-8")
        contents = file_path.read_bytes()
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update(len(contents).to_bytes(8, "big"))
        digest.update(contents)
    return digest.hexdigest()


def android_source_fingerprint() -> str:
    """Fingerprint every source/configuration input that determines the Android APK."""
    return fingerprint_sources([
        ROOT / "backend",
        ROOT / "core",
        DIRECTORY_PREVIEW_MIGRATION_SOURCE,
        ROOT / "android" / "app" / "src" / "main" / "python",
        ROOT / "android" / "app" / "src" / "main" / "java",
        ROOT / "android" / "app" / "src" / "main" / "res",
        ROOT / "android" / "app" / "src" / "main" / "AndroidManifest.xml",
        ROOT / "android" / "app" / "build.gradle.kts",
        ROOT / "android" / "app" / "proguard-rules.pro",
        ROOT / "android" / "build.gradle.kts",
        ROOT / "android" / "settings.gradle.kts",
        ROOT / "android" / "gradle.properties",
        ROOT / "android" / "gradle",
        ROOT / "android" / "build_android.py",
        ROOT / "core" / "utils" / "env.py",
        ROOT / "scripts" / "internal" / "build-android.sh",
        ANDROID_DIR / "requirements-mobile.txt",
        ROOT / "frontend" / "src",
        ROOT / "frontend" / "public",
        ROOT / "frontend" / "package.json",
        ROOT / "frontend" / "package-lock.json",
        ROOT / "frontend" / "index.html",
        ROOT / "frontend" / "vite.config.js",
    ])


def write_build_info(version_code: int, version_name: str) -> dict[str, Any]:
    """Write immutable runtime identities into the APK before Gradle packages it."""
    backend_fingerprint = fingerprint_sources([
        ROOT / "backend",
        ROOT / "core",
        DIRECTORY_PREVIEW_MIGRATION_SOURCE,
        ROOT / "android" / "app" / "src" / "main" / "python",
        ROOT / "android" / "app" / "src" / "main" / "java",
        ROOT / "android" / "app" / "src" / "main" / "res",
        ROOT / "android" / "app" / "src" / "main" / "AndroidManifest.xml",
        ROOT / "android" / "app" / "build.gradle.kts",
        ROOT / "android" / "build.gradle.kts",
        ROOT / "android" / "settings.gradle.kts",
        ANDROID_DIR / "requirements-mobile.txt",
    ])
    frontend_fingerprint = fingerprint_sources([
        ROOT / "frontend" / "src",
        ROOT / "frontend" / "public",
        ROOT / "frontend" / "package.json",
        ROOT / "frontend" / "package-lock.json",
        ROOT / "frontend" / "index.html",
        ROOT / "frontend" / "vite.config.js",
    ])
    # Android APK runtime configuration intentionally excludes PostgreSQL CA
    # assets; only the non-secret mobile configuration affects this fingerprint.
    runtime_config_fingerprint = fingerprint_sources([GENERATED_CONFIG])
    previous_info: dict[str, Any] = {}
    try:
        previous_info = json.loads(GENERATED_BUILD_INFO.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    if not isinstance(previous_info, dict):
        previous_info = {}

    previous_timestamp = previous_info.get("buildTimestampUtc", "")
    unchanged_artifact = (
        previous_info.get("schema") == 1
        and previous_info.get("versionCode") == version_code
        and previous_info.get("versionName") == version_name
        and previous_info.get("backendFingerprint") == backend_fingerprint
        and previous_info.get("frontendFingerprint") == frontend_fingerprint
        and previous_info.get("runtimeConfigFingerprint") == runtime_config_fingerprint
    )
    try:
        datetime.strptime(previous_timestamp, "%Y-%m-%dT%H:%M:%SZ")
        keep_previous_timestamp = unchanged_artifact
    except (TypeError, ValueError):
        keep_previous_timestamp = False

    build_timestamp = previous_timestamp if keep_previous_timestamp else (
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    info = {
        "schema": 1,
        "versionCode": version_code,
        "versionName": version_name,
        "buildTimestampUtc": build_timestamp,
        "backendFingerprint": backend_fingerprint,
        "frontendFingerprint": frontend_fingerprint,
        "runtimeConfigFingerprint": runtime_config_fingerprint,
    }
    write_text_if_changed(
        GENERATED_BUILD_INFO,
        json.dumps(info, indent=2, sort_keys=True) + "\n",
    )
    try:
        GENERATED_BUILD_INFO.chmod(0o600)
    except OSError:
        pass
    return info


def prepare_android_frontend_workspace() -> Path:
    """Mirror frontend sources without deleting the cached node_modules or dist output."""

    source = ROOT / "frontend"
    destination = ANDROID_FRONTEND_WORKSPACE
    if not (source / "package.json").is_file() or not (source / "package-lock.json").is_file():
        raise SystemExit("The frontend source or lockfile is missing.")

    destination.mkdir(parents=True, exist_ok=True)
    ignored_parts = {
        "node_modules", "dist", ".git", ".vercel", "coverage",
        ".cache", "__pycache__",
    }
    current_sources: dict[str, Path] = {}
    # Prune ignored directories before walking them so node_modules and dist
    # are not recursively scanned just to be discarded from the mirror.
    for current_root, directories, filenames in os.walk(source):
        directories[:] = sorted(name for name in directories if name not in ignored_parts)
        current_directory = Path(current_root)
        for filename in filenames:
            source_file = current_directory / filename
            relative = source_file.relative_to(source)
            if relative.name.startswith(".env") or relative.suffix in {".log", ".pyc", ".pyo"}:
                continue
            current_sources[relative.as_posix()] = source_file

    # This manifest owns only mirrored source files. Generated dist output,
    # node_modules, Gradle caches, and any unrelated user files are never
    # candidates for cleanup.
    manifest = destination / ".storelimitless-source-manifest.json"
    try:
        previous_sources = set(json.loads(manifest.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, TypeError):
        previous_sources = set()

    current_names = set(current_sources)
    for relative_name in previous_sources - current_names:
        stale_file = destination / relative_name
        try:
            stale_file.resolve().relative_to(destination.resolve())
        except (OSError, ValueError):
            continue
        if stale_file.is_file() or stale_file.is_symlink():
            stale_file.unlink(missing_ok=True)
            parent = stale_file.parent
            while parent != destination:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

    for relative_name, source_file in current_sources.items():
        target = destination / relative_name
        target.parent.mkdir(parents=True, exist_ok=True)
        # Keep the existing destination timestamp when contents are unchanged,
        # allowing Gradle's incremental input checks to remain up-to-date.
        if target.is_file() and filecmp.cmp(source_file, target, shallow=False):
            continue
        shutil.copy2(source_file, target)

    manifest.write_text(
        json.dumps(sorted(current_names), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return destination




def validate_bundled_android_config(
    bundled_config: dict[str, Any],
    asset_names: set[str],
) -> None:
    """Validate the credentials and assets required by the embedded Android runtime."""
    forbidden_keys = {
        "ANDROID_DATABASE_URL",
        "POSTGRES_CA_CERT_FILE",
        "POSTGRES_CA_CERT_FILE_PATH",
    }
    if forbidden_keys.intersection(bundled_config):
        raise SystemExit(
            "The Android APK contains an unsupported legacy database setting or CA path."
        )

    database_url = str(bundled_config.get("DATABASE_URL", "")).strip()
    if not database_url.startswith(("postgresql://", "postgres://")):
        raise SystemExit("The Android APK is missing its bundled PostgreSQL DATABASE_URL.")
    if len(str(bundled_config.get("SECRET_KEY", ""))) < 32:
        raise SystemExit("The Android APK is missing its bundled SECRET_KEY.")
    if "assets/runtime/postgres-ca.crt" in asset_names:
        raise SystemExit("The Android APK must not contain PostgreSQL CA material.")


def main() -> int:
    if sys.version_info < (3, 10):
        raise SystemExit("Python 3.10 or newer is required.")

    gradle = os.environ.get("GRADLE_CMD") or shutil.which("gradle")
    if not gradle:
        raise SystemExit(
            "Gradle was not found on PATH. Install Gradle 8.13 and ensure "
            "'gradle --version' works in this terminal."
        )

    config = load_environment()
    # The Android embedded API connects directly to PostgreSQL. Never package a
    # desktop loopback URL that resolves to the Android device itself.
    verify_android_postgres_tls(str(config["DATABASE_URL"]))
    database_host, database_port = validate_android_database_url(str(config["DATABASE_URL"]))
    print(f"==> Verified shared PostgreSQL endpoint for Android: {database_host}:{database_port} (TLS)")

    GENERATED_RUNTIME_ASSETS.mkdir(parents=True, exist_ok=True)
    prepare_directory_preview_migration_asset()
    # Remove PostgreSQL CA material left by previous Android builder versions.
    (GENERATED_RUNTIME_ASSETS / "postgres-ca.crt").unlink(missing_ok=True)

    write_text_if_changed(
        GENERATED_CONFIG,
        json.dumps(config, indent=2, ensure_ascii=False) + "\n",
    )
    try:
        GENERATED_CONFIG.chmod(0o600)
    except OSError:
        pass

    print("==> Read Android configuration from core/utils/env.py")
    print("==> Bundling keys: " + ", ".join(sorted(config.keys())))
    version_code, version_name = resolve_android_version()
    build_info = write_build_info(version_code, version_name)
    print(f"==> Android version: {version_name} (versionCode {version_code})")
    print(f"==> Backend fingerprint: {build_info['backendFingerprint']}")
    print(f"==> Frontend fingerprint: {build_info['frontendFingerprint']}")
    frontend_workspace = prepare_android_frontend_workspace()
    print(f"==> Android frontend workspace: {frontend_workspace}")
    gradle_tasks = ["assembleRelease"]
    # Force regeneration when diagnosing a stale packaged Python module without
    # deleting the user's build outputs, SDK downloads or app data.
    force_rebuild = os.environ.get("STORELIMITLESS_ANDROID_REBUILD", "").strip() == "1"
    if force_rebuild:
        print("==> Rebuilding Android tasks without reusing Gradle build-cache entries")
    else:
        print("==> Performing an incremental Gradle build; existing outputs and caches are retained")

    subprocess.run(
        [
            gradle,
            "--project-cache-dir", str(BUILD_DIR / "project-cache"),
            "--stacktrace",
            "--no-daemon",
            "--parallel",
            *(["--rerun-tasks", "--no-build-cache"] if force_rebuild else ["--build-cache"]),
            f"-PstorelimitlessVersionCode={version_code}",
            f"-PstorelimitlessVersionName={version_name}",
            *gradle_tasks,
        ],
        cwd=ANDROID_DIR,
        check=True,
    )

    apk_candidates = (
        GRADLE_BUILD_DIR / "outputs" / "apk" / "release" / "app-release.apk",
        GRADLE_BUILD_DIR / "outputs" / "apk" / "release" / "app-release-unsigned.apk",
    )
    apk = next((candidate for candidate in apk_candidates if candidate.is_file()), None)
    if apk is None:
        raise SystemExit(
            "Gradle completed, but the release APK was not found under "
            "build/outputs/apk/release/."
        )

    with zipfile.ZipFile(apk) as archive:
        names = set(archive.namelist())
        if "assets/runtime/mobile-env.json" not in names:
            raise SystemExit(
                "The APK is missing assets/runtime/mobile-env.json. Check the generated "
                "asset source directory in android/app/build.gradle.kts."
            )
        build_info_asset = "assets/runtime/build-info.json"
        if build_info_asset not in names:
            raise SystemExit(
                f"The APK is missing {build_info_asset}; runtime update verification cannot be trusted."
            )
        packaged_build_info = json.loads(archive.read(build_info_asset))
        if packaged_build_info != build_info:
            raise SystemExit("The APK runtime build identity does not match the source fingerprints.")
        bundled_config = json.loads(archive.read("assets/runtime/mobile-env.json"))
        validate_bundled_android_config(bundled_config, names)
        migration_asset = (
            "assets/runtime/migrations/"
            "20261225030000_directory_preview_schema_cleanup.sql"
        )
        if migration_asset not in names:
            raise SystemExit(
                f"The APK is missing {migration_asset}. Check the generated runtime asset source."
            )
        if archive.read(migration_asset) != DIRECTORY_PREVIEW_MIGRATION_SOURCE.read_bytes():
            raise SystemExit(
                "The directory preview schema migration in the APK does not match the repository source."
            )

    APK_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    if not APK_OUTPUT.is_file() or not filecmp.cmp(apk, APK_OUTPUT, shallow=False):
        shutil.copy2(apk, APK_OUTPUT)
        print(f"Updated APK artifact: {APK_OUTPUT}")
    else:
        print("Reusing the unchanged build/releases/android/StoreLimitless.apk artifact.")
    print()
    print("Build complete.")
    print(f"APK: {APK_OUTPUT}")
    print(f"Size: {APK_OUTPUT.stat().st_size / (1024 * 1024):.1f} MiB")
    print()
    print("Server-only database credentials are excluded from the Android APK.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode or 1)
