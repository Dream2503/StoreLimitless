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
import subprocess
import sys
import time
import zipfile
import socket
import ssl
import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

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
GENERATED_CA_CERT = GENERATED_RUNTIME_ASSETS / "postgres-ca.crt"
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

STRING_KEYS = (
    "DATABASE_URL",
    "ANDROID_DATABASE_URL",
    "SECRET_KEY",
    "GOOGLE_API_KEY",
    "DISCORD_TOKEN",
    "POSTGRES_CA_CERT_FILE",
)
LIST_KEYS = (
    "DISCORD_FILE_DUMP_IDS",
)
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


def load_environment() -> dict[str, str | list[int]]:
    if not ENV_FILE.is_file():
        raise SystemExit(f"Environment file not found: {ENV_FILE}")

    try:
        source = ENV_FILE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(ENV_FILE))
    except (OSError, SyntaxError) as error:
        raise SystemExit(f"Could not parse {ENV_FILE}: {error}") from error

    visitor = EnvLiteralVisitor()
    visitor.visit(tree)
    found = visitor.values

    # Optional environment values are included with safe empty defaults.
    config: dict[str, str | list[int]] = {
        "GOOGLE_API_KEY": "",
        "DISCORD_TOKEN": "",
        "DISCORD_FILE_DUMP_IDS": [],
        "POSTGRES_CA_CERT_FILE": "",
        "ANDROID_DATABASE_URL": "",
    }

    missing = [key for key in ("DATABASE_URL", "SECRET_KEY") if key not in found]
    if missing:
        names = ", ".join(missing)
        raise SystemExit(
            f"Missing literal assignment(s) in {ENV_FILE}: {names}. "
            "Use assignments such as DATABASE_URL: str = \"postgresql://...\" "
            "and SECRET_KEY: str = \"...\". Dynamic os.environ.get(...) "
            "expressions are not extracted."
        )

    for key in STRING_KEYS:
        if key in found:
            if not isinstance(found[key], str):
                raise SystemExit(f"{key} must be assigned a quoted string in {ENV_FILE}.")
            config[key] = found[key].strip()

    for key in LIST_KEYS:
        if key in found:
            ids = found[key]
            if (not isinstance(ids, list) or not ids
                    or any(type(cid) is not int or cid <= 0 for cid in ids)
                    or len(set(ids)) != len(ids)):
                raise SystemExit(f"{key} must be a nonempty list of unique positive integers in {ENV_FILE}.")
            config[key] = ids

    database_url = resolve_android_database_url(config)
    secret_key = str(config["SECRET_KEY"])
    has_discord = bool(config["DISCORD_TOKEN"] and config["DISCORD_FILE_DUMP_IDS"])

    if not database_url.startswith(("postgresql://", "postgres://")):
        raise SystemExit("The Android PostgreSQL URL must use postgresql:// or postgres://.")
    if len(secret_key) < 32:
        raise SystemExit("SECRET_KEY must contain at least 32 characters.")
    if not has_discord:
        raise SystemExit("Configure DISCORD_TOKEN and a nonempty DISCORD_FILE_DUMP_IDS list in core/utils/env.py.")

    return config




def resolve_android_database_url(config: dict[str, str | list[int]]) -> str:
    """Select the network-reachable PostgreSQL endpoint used by Android.

    Desktop DATABASE_URL may intentionally point at loopback on the developer
    machine. That address would point back to the phone inside the APK, so
    Android can override it with a separate ANDROID_DATABASE_URL assignment.
    """
    override = os.environ.get("STORELIMITLESS_ANDROID_DATABASE_URL", "").strip()
    if not override:
        override = str(config.get("ANDROID_DATABASE_URL", "")).strip()
    database_url = override or str(config.get("DATABASE_URL", "")).strip()

    try:
        parsed = urlsplit(database_url)
        host = parsed.hostname or ""
        port = parsed.port or 5432
    except ValueError as error:
        raise SystemExit("The Android PostgreSQL URL contains an invalid hostname or port.") from error

    if parsed.scheme not in {"postgresql", "postgres"} or not host:
        raise SystemExit(
            "The Android PostgreSQL URL must contain a PostgreSQL scheme and hostname. "
            "Set ANDROID_DATABASE_URL in core/utils/env.py to the address reachable by the phone."
        )

    normalized_host = host.rstrip(".").lower()
    is_loopback = normalized_host in {"localhost", "localhost.localdomain"} or normalized_host.endswith(".localhost")
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(normalized_host).is_loopback
        except ValueError:
            pass
    if is_loopback:
        raise SystemExit(
            f"Android PostgreSQL is configured as {host}:{port}, which points to the Android device itself. "
            "Set a separate literal ANDROID_DATABASE_URL in core/utils/env.py to the VM's reachable "
            "PostgreSQL hostname/IP (or a private VPN address). Ensure PostgreSQL listens on that "
            "interface, pg_hba.conf permits the device, the firewall restricts access appropriately, "
            "and verified TLS is enabled. Do not use 127.0.0.1 or localhost for the Android URL."
        )

    # The runtime consumes one canonical DATABASE_URL key. Never package the
    # build-only override separately or leave an ambiguous desktop endpoint.
    config["DATABASE_URL"] = database_url
    config.pop("ANDROID_DATABASE_URL", None)
    return database_url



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
        relative = file_path.relative_to(ROOT).as_posix().encode("utf-8")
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
    runtime_inputs = [GENERATED_CONFIG]
    if GENERATED_CA_CERT.is_file():
        runtime_inputs.append(GENERATED_CA_CERT)
    runtime_config_fingerprint = fingerprint_sources(runtime_inputs)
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


def resolve_postgres_ca_certificate(config: dict[str, str | list[int]]) -> Path | None:
    """Resolve an optional VM PostgreSQL CA certificate without embedding its host path."""
    configured = os.environ.get("STORELIMITLESS_POSTGRES_CA_FILE", "").strip()
    configured = configured or str(config.get("POSTGRES_CA_CERT_FILE", "")).strip()
    config.pop("POSTGRES_CA_CERT_FILE", None)

    if configured:
        candidate = Path(configured).expanduser()
        if not candidate.is_absolute():
            candidate = ROOT / candidate
        candidate = candidate.resolve()
        if not candidate.is_file():
            raise SystemExit(
                "The configured PostgreSQL CA certificate was not found. "
                "Copy the VM's CA certificate to this machine and set "
                "POSTGRES_CA_CERT_FILE in core/utils/env.py or "
                "STORELIMITLESS_POSTGRES_CA_FILE in the build environment."
            )
    else:
        candidates = (
            ROOT / "core" / "utils" / "postgres-ca.crt",
            ROOT / "core" / "utils" / "postgres-ca.pem",
            ROOT / "certs" / "postgres-ca.crt",
            ROOT / "postgres-ca.crt",
            ROOT / "android" / "app" / "src" / "main" / "res" / "raw" / "postgres-ca.crt",
            ROOT / "android" / "app" / "src" / "main" / "res" / "raw" / "postgres_ca.crt",
        )
        candidate = next((item for item in candidates if item.is_file()), None)
        if candidate is None:
            return None

    try:
        certificate_text = candidate.read_text(encoding="ascii")
        if "-----BEGIN CERTIFICATE-----" not in certificate_text or "-----END CERTIFICATE-----" not in certificate_text:
            raise ValueError("No PEM certificate block was found.")
        # OpenSSL parses the entire PEM bundle here, catching malformed files
        # before Gradle creates an APK that cannot establish database TLS.
        ssl.create_default_context().load_verify_locations(cadata=certificate_text)
    except (OSError, UnicodeDecodeError, ssl.SSLError, ValueError) as error:
        raise SystemExit(f"Invalid PostgreSQL CA certificate at {candidate}: {error}") from error
    return candidate


def verify_postgres_tls(database_url: str, ca_certificate: Path | None) -> None:
    """Verify the actual PostgreSQL TLS endpoint before producing the Android APK."""
    parsed = urlsplit(database_url)
    host = parsed.hostname
    if not host:
        raise SystemExit("DATABASE_URL must include a PostgreSQL hostname for Android TLS verification.")
    try:
        port = parsed.port or 5432
    except ValueError as error:
        raise SystemExit("DATABASE_URL contains an invalid PostgreSQL port.") from error

    ssl_mode = str(parse_qs(parsed.query).get("sslmode", ["require"])[0]).lower()
    if ssl_mode in {"disable", "allow", "prefer"}:
        raise SystemExit(
            "Android PostgreSQL connections require verified TLS. "
            "Use sslmode=require, verify-ca, or verify-full in DATABASE_URL."
        )

    try:
        try:
            import certifi
            context = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            context = ssl.create_default_context()
        if ca_certificate is not None:
            context.load_verify_locations(cafile=str(ca_certificate))
        # PostgreSQL negotiates TLS with an eight-byte SSLRequest before the
        # ordinary TLS handshake; probing with HTTPS would test the wrong protocol.
        with socket.create_connection((host, port), timeout=10) as raw_socket:
            raw_socket.settimeout(10)
            raw_socket.sendall(struct.pack("!II", 8, 80877103))
            if raw_socket.recv(1) != b"S":
                raise ssl.SSLError("PostgreSQL server did not accept an SSL connection")
            with context.wrap_socket(raw_socket, server_hostname=host) as secure_socket:
                if not secure_socket.getpeercert(binary_form=True):
                    raise ssl.SSLError("PostgreSQL server did not present a TLS certificate")
    except (OSError, ssl.SSLError, TimeoutError) as error:
        ca_hint = (
            "Verify that POSTGRES_CA_CERT_FILE points to the VM certificate's issuing CA."
            if ca_certificate is not None
            else "If the VM uses a private or self-signed CA, copy that CA certificate to core/utils/postgres-ca.crt "
                 "or set POSTGRES_CA_CERT_FILE in core/utils/env.py."
        )
        raise SystemExit(
            f"Could not verify PostgreSQL TLS at {host}:{port}. "
            f"Android local fallback would not be able to trust this database. {ca_hint}"
        ) from error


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
    ca_certificate = resolve_postgres_ca_certificate(config)
    verify_postgres_tls(str(config["DATABASE_URL"]), ca_certificate)

    GENERATED_RUNTIME_ASSETS.mkdir(parents=True, exist_ok=True)
    prepare_directory_preview_migration_asset()
    # Package only the CA that actually validates the configured VM database.
    # Publicly trusted certificates use Android's bundled Certifi roots instead.
    if ca_certificate is not None:
        certificate_text = ca_certificate.read_text(encoding="ascii").strip() + "\n"
        write_text_if_changed(GENERATED_CA_CERT, certificate_text, encoding="ascii")
        try:
            GENERATED_CA_CERT.chmod(0o600)
        except OSError:
            pass
        print("==> Bundling the configured VM PostgreSQL CA certificate")
    else:
        GENERATED_CA_CERT.unlink(missing_ok=True)
        print("==> VM PostgreSQL TLS verified against public trusted roots; no extra CA asset needed")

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
        certificate_asset = "assets/runtime/postgres-ca.crt"
        if ca_certificate is not None:
            if certificate_asset not in names:
                raise SystemExit(
                    f"The APK is missing {certificate_asset}. Check the generated "
                    "asset source directory in android/app/build.gradle.kts."
                )
            if archive.read(certificate_asset) != GENERATED_CA_CERT.read_bytes():
                raise SystemExit(
                    "The VM PostgreSQL CA in the APK does not match the configured source certificate."
                )
        elif certificate_asset in names:
            raise SystemExit(
                "The APK contains a stale PostgreSQL CA certificate even though no custom CA is configured."
            )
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
    print(
        "WARNING: this testing APK contains the credentials from core/utils/env.py. "
        "Anyone who obtains the APK can extract them. Do not publish or share it."
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode or 1)
