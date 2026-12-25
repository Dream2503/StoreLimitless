"""Small async retry helper for idempotent database reads."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")


async def retry_transient_read(
    operation: Callable[[], Awaitable[T]],
    *,
    retryable_errors: tuple[type[BaseException], ...],
    attempts: int = 3,
    base_delay: float = 0.25,
) -> T:
    """Retry a complete read after transient connection errors with bounded backoff.

    The operation must be safe to repeat. Each retry is expected to acquire its
    own database connection rather than reuse a failed connection or cursor.
    """
    if attempts < 1:
        raise ValueError("attempts must be at least one")
    if base_delay < 0:
        raise ValueError("base_delay cannot be negative")

    for attempt in range(attempts):
        try:
            return await operation()
        except retryable_errors:
            if attempt + 1 >= attempts:
                raise
            await asyncio.sleep(base_delay * (2 ** attempt))

    raise RuntimeError("unreachable")
