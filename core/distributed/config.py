"""Validated settings for the optional distributed transfer deployment."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import os
from urllib.parse import urlsplit

from core.config import DISTRIBUTED, WORKER


@dataclass(frozen=True, slots=True)
class DistributedSettings:
    enabled: bool
    role: str
    primary_private_url: str
    worker_private_url: str
    worker_bind_host: str
    worker_port: int
    auth_token: str
    heartbeat_interval: float
    worker_timeout: float

    @classmethod
    def from_environment(cls) -> "DistributedSettings":
        """Load settings only when a distributed process is explicitly started."""
        settings = cls(
            enabled=DISTRIBUTED,
            role=WORKER,
            primary_private_url=os.environ.get("PRIMARY_PRIVATE_URL", "").strip().rstrip("/"),
            worker_private_url=os.environ.get("WORKER_PRIVATE_URL", "").strip().rstrip("/"),
            worker_bind_host=os.environ.get("WORKER_BIND_HOST", "127.0.0.1").strip(),
            worker_port=int(os.environ.get("WORKER_PORT", "8765")),
            auth_token=os.environ.get("WORKER_AUTH_TOKEN", ""),
            heartbeat_interval=float(os.environ.get("WORKER_HEARTBEAT_INTERVAL", "5")),
            worker_timeout=float(os.environ.get("WORKER_TIMEOUT", "20")),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if not self.enabled:
            raise RuntimeError("Distributed settings cannot be initialized while DISTRIBUTED=False.")
        if self.role not in {"primary", "secondary"}:
            raise RuntimeError("WORKER must be either 'primary' or 'secondary'.")
        if len(self.auth_token) < 32:
            raise RuntimeError("WORKER_AUTH_TOKEN must contain at least 32 characters.")
        if not 1 <= self.worker_port <= 65535:
            raise RuntimeError("WORKER_PORT must be between 1 and 65535.")
        if self.heartbeat_interval <= 0 or self.worker_timeout <= self.heartbeat_interval:
            raise RuntimeError("WORKER_TIMEOUT must be greater than a positive WORKER_HEARTBEAT_INTERVAL.")
        if self.role == "primary":
            _validate_private_http_url(self.worker_private_url, "WORKER_PRIVATE_URL")
        else:
            _validate_private_http_url(self.primary_private_url, "PRIMARY_PRIVATE_URL")
            _validate_bind_host(self.worker_bind_host)


def _validate_private_http_url(value: str, name: str) -> None:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise RuntimeError(f"{name} must be an HTTP(S) URL using a private IP address.")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise RuntimeError(f"{name} must contain only the worker base URL, without path, query, or fragment.")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError as error:
        raise RuntimeError(f"{name} must use a literal private IP address, not a public hostname.") from error
    if not address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified:
        raise RuntimeError(f"{name} must use a routable private-network IP address.")


def _validate_bind_host(value: str) -> None:
    try:
        address = ipaddress.ip_address(value)
    except ValueError as error:
        raise RuntimeError("WORKER_BIND_HOST must be a literal private-network IP address.") from error
    if not (address.is_private or address.is_loopback) or address.is_unspecified or address.is_link_local:
        raise RuntimeError("WORKER_BIND_HOST must be a private interface address, not a public or wildcard address.")
