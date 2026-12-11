"""Define filesystem locations, Discord settings, and process-wide logging configuration."""

from __future__ import annotations

import os
import platform
import sys
from logging import INFO, WARNING, basicConfig, getLogger
from threading import RLock
from pathlib import Path
from enum import Enum
from typing import Literal, TextIO

from filelock import FileLock

class HostingMode(str, Enum):
    """Supported StoreLimitless hosting modes."""

    LOCAL = "LOCAL"
    CLOUD = "CLOUD"
    VM = "VM"


# The desktop builder depends on this typed literal and replaces its value in isolated LOCAL/CLOUD copies.
HOST: Literal["LOCAL", "CLOUD", "VM"] = "LOCAL"


def _resolve_hosting_mode() -> HostingMode:
    """Read and validate the single HOST selector; LOCAL remains the default."""
    value = os.environ.get("HOST", HOST).strip().upper()
    try:
        return HostingMode(value)
    except ValueError as error:
        supported = ", ".join(mode.value for mode in HostingMode)
        raise RuntimeError(
            f"Unsupported HOST={value!r}. Supported hosting modes: {supported}."
        ) from error


HOST_MODE: HostingMode = _resolve_hosting_mode()
HOST = HOST_MODE.value

# Stable public API URL and the named Tunnel connector configuration.
VM_BACKEND_URL = os.environ.get(
    "VM_BACKEND_URL", "https://cdn.storelimitless.workers.dev"
).strip().rstrip("/")
VM_TUNNEL_HOSTNAME = os.environ.get("VM_TUNNEL_HOSTNAME", "").strip().lower().rstrip(".")
VM_TUNNEL_TOKEN = os.environ.get("VM_TUNNEL_TOKEN", "").strip()
VM_TUNNEL_TOKEN_FILE = os.environ.get("VM_TUNNEL_TOKEN_FILE", "").strip()

if HOST_MODE is HostingMode.VM:
    from urllib.parse import urlsplit

    parsed_vm_backend = urlsplit(VM_BACKEND_URL)
    if (
        parsed_vm_backend.scheme != "https"
        or parsed_vm_backend.hostname != "cdn.storelimitless.workers.dev"
        or parsed_vm_backend.username
        or parsed_vm_backend.password
        or parsed_vm_backend.query
        or parsed_vm_backend.fragment
        or parsed_vm_backend.path not in {"", "/"}
    ):
        raise RuntimeError("HOST=VM requires VM_BACKEND_URL=https://cdn.storelimitless.workers.dev.")
    if (
        not VM_TUNNEL_HOSTNAME
        or "." not in VM_TUNNEL_HOSTNAME
        or any(not part or not part.replace("-", "").isalnum() for part in VM_TUNNEL_HOSTNAME.split("."))
        or VM_TUNNEL_HOSTNAME in {"localhost", "cdn.storelimitless.workers.dev"}
    ):
        raise RuntimeError("HOST=VM requires VM_TUNNEL_HOSTNAME, the public hostname of your existing named Cloudflare Tunnel.")
    if bool(VM_TUNNEL_TOKEN) == bool(VM_TUNNEL_TOKEN_FILE):
        raise RuntimeError("Set exactly one of VM_TUNNEL_TOKEN or VM_TUNNEL_TOKEN_FILE.")
IS_ANDROID: bool = os.environ.get("STORELIMITLESS_PLATFORM", "").strip().lower() == "android"
FROZEN: bool = bool(getattr(sys, "frozen", False))

if IS_ANDROID:
    configured_data_dir = os.environ.get("STORELIMITLESS_DATA_DIR", "").strip()
    if not configured_data_dir:
        raise RuntimeError("STORELIMITLESS_DATA_DIR must be set by the Android application.")
    BASE_DIR: Path = Path(configured_data_dir).expanduser().resolve()
    BASE_DIR.mkdir(parents=True, exist_ok=True)

elif FROZEN:
    if platform.system() == "Windows":
        BASE_DIR: Path = Path(os.getenv("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "StoreLimitless"

    else:
        BASE_DIR = Path(os.getenv("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "storeLimitless"

    BASE_DIR.mkdir(parents=True, exist_ok=True)

else:
    BASE_DIR = Path(__file__).resolve().parent.parent / "data"

TRANSFER_PATH: Path = BASE_DIR / "transfer"
TRANSFER_PATH.mkdir(parents=True, exist_ok=True)

BACKUP_DIR: Path = (
    TRANSFER_PATH / "backup"
    if IS_ANDROID
    else BASE_DIR.parent / "backend" / "database" / "backup"
)
if not IS_ANDROID:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

RESOURCE_DIR: Path = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
FRONTEND_DIST: Path = RESOURCE_DIR / "frontend" / "dist"

# Android writes logs to its app-owned shared media directory
# (Phone storage/Android/media/<applicationId>/logs) so users can retrieve them
# with the device file manager. Other platforms retain the normal data path.
LOG_DIR: Path = Path(
    os.environ.get("STORELIMITLESS_LOG_DIR", str(BASE_DIR))
).expanduser().resolve()
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_PATH: Path = LOG_DIR / "logs.log"
LOG_LOCK_PATH: Path = LOG_DIR / "logs.lock"
LOG_HANDLER: TextIO = open(LOG_PATH, "a", encoding="utf-8")
# Android runs the embedded backend in one application process. A thread lock
# is sufficient there and avoids POSIX flock(), which Android shared storage
# does not implement. Desktop keeps the inter-process FileLock.
LOCK = RLock() if IS_ANDROID else FileLock(LOG_LOCK_PATH)

basicConfig(level=INFO, filename=LOG_PATH, filemode="a", format="[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s")
getLogger("httpx").setLevel(WARNING)
getLogger("discord.client").setLevel(WARNING)
getLogger("discord.gateway").setLevel(WARNING)
