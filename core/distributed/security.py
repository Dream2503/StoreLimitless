"""Replay-resistant HMAC authentication for private worker HTTP requests."""

from __future__ import annotations

from collections import OrderedDict
from hashlib import sha256
import hmac
import re
import secrets
import time


class ReplayError(PermissionError):
    """Raised when a signed request is stale or its nonce was already used."""


class NonceStore:
    """Bounded process-local replay cache; requests expire after the allowed clock skew."""

    def __init__(self, *, max_entries: int = 10_000) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.max_entries = max_entries
        self._seen: OrderedDict[str, float] = OrderedDict()

    def consume(self, nonce: str, *, now: float, max_age: int) -> None:
        expired_before = now - max_age
        while self._seen:
            first_nonce, first_seen = next(iter(self._seen.items()))
            if first_seen >= expired_before:
                break
            self._seen.pop(first_nonce, None)
        if nonce in self._seen:
            raise ReplayError("Worker request nonce has already been used.")
        self._seen[nonce] = now
        while len(self._seen) > self.max_entries:
            self._seen.popitem(last=False)


def _signature(secret: str, method: str, path: str, timestamp: str, nonce: str, body: bytes) -> str:
    body_hash = sha256(body).hexdigest()
    canonical = "\n".join((method.upper(), path, timestamp, nonce, body_hash)).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), canonical, sha256).hexdigest()


def sign_request(secret: str, method: str, path: str, body: bytes, *, timestamp: int | None = None,
                 nonce: str | None = None) -> dict[str, str]:
    if len(secret) < 32:
        raise ValueError("Worker shared secret must contain at least 32 characters.")
    timestamp_value = str(int(time.time()) if timestamp is None else timestamp)
    nonce_value = nonce or secrets.token_urlsafe(18)
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", nonce_value):
        raise ValueError("Worker nonce has an invalid format.")
    return {
        "X-Worker-Timestamp": timestamp_value,
        "X-Worker-Nonce": nonce_value,
        "X-Worker-Signature": _signature(secret, method, path, timestamp_value, nonce_value, body),
    }


def verify_request(secret: str, method: str, path: str, body: bytes, headers: dict[str, str],
                   nonce_store: NonceStore, *, now: int | None = None, max_age: int = 30) -> None:
    if len(secret) < 32:
        raise PermissionError("Worker authentication is not configured.")
    try:
        timestamp = headers["X-Worker-Timestamp"]
        nonce = headers["X-Worker-Nonce"]
        supplied = headers["X-Worker-Signature"]
        timestamp_value = int(timestamp)
    except (KeyError, TypeError, ValueError) as error:
        raise PermissionError("Worker authentication headers are missing or invalid.") from error
    current = int(time.time()) if now is None else now
    if abs(current - timestamp_value) > max_age:
        raise ReplayError("Worker request timestamp is outside the allowed clock skew.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", nonce):
        raise PermissionError("Worker request nonce is invalid.")
    expected = _signature(secret, method, path, timestamp, nonce, body)
    if not hmac.compare_digest(expected, supplied):
        raise PermissionError("Worker request signature is invalid.")
    nonce_store.consume(nonce, now=float(current), max_age=max_age)
