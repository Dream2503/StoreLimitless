"""Small authenticated HTTP client for primary-to-worker communication."""

from __future__ import annotations

import ipaddress
import json
from urllib.parse import urlsplit

import aiohttp

from core.distributed.security import sign_request


class WorkerHTTPClient:
    """Reuse one bounded connection pool and sign every private worker request."""

    def __init__(self, base_url: str, auth_token: str, *, timeout: float = 20.0) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Worker URL must be an HTTP(S) URL without embedded credentials.")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError("Worker URL must be a base URL without a path, query, or fragment.")
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError as error:
            raise ValueError("Worker URL must use a literal private IP address.") from error
        if not address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified:
            raise ValueError("Worker URL must target a routable private-network IP address.")
        if len(auth_token) < 32:
            raise ValueError("Worker authentication token must contain at least 32 characters.")
        if timeout <= 0:
            raise ValueError("Worker HTTP timeout must be positive.")
        self.base_url = base_url.rstrip("/")
        self.auth_token = auth_token
        self.timeout = aiohttp.ClientTimeout(total=timeout, connect=min(timeout, 5), sock_read=timeout)
        self._session: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=8, limit_per_host=8, enable_cleanup_closed=True)
            self._session = aiohttp.ClientSession(timeout=self.timeout, connector=connector)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def request_json(self, method: str, path: str, payload: dict | None = None) -> dict:
        if (not path.startswith("/") or path.startswith("//") or "?" in path or "#" in path
                or "\\" in path or any(part in {".", ".."} for part in path.split("/"))):
            raise ValueError("Worker request path must be a normalized absolute API path without query or fragment.")
        if method.upper() not in {"GET", "POST", "DELETE"}:
            raise ValueError("Worker HTTP method is not supported.")
        if self._session is None or self._session.closed:
            await self.start()
        body = b"" if payload is None else json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers = sign_request(self.auth_token, method, path, body)
        headers["Content-Type"] = "application/json"
        assert self._session is not None
        async with self._session.request(
            method.upper(), self.base_url + path, data=body, headers=headers, allow_redirects=False,
        ) as response:
            response.raise_for_status()
            value = await response.json(content_type=None)
            if not isinstance(value, dict):
                raise ValueError("Worker endpoint returned a non-object JSON response.")
            return value
