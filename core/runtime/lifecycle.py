"""Cancellation-resistant helpers for deterministic application teardown.

Each resource remains owned by the component that created it. These helpers
only ensure cleanup awaitables finish despite cancellation; they do not hide
cleanup errors or release resources on behalf of their owners.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class CleanupFailure:
    """A cleanup owner and the exception it raised."""

    owner: str
    error: BaseException


@dataclass(frozen=True, slots=True)
class CleanupReport:
    """Results of a cleanup sequence, including deferred caller cancellation."""

    failures: tuple[CleanupFailure, ...] = ()
    cancelled: bool = False

    @property
    def succeeded(self) -> bool:
        return not self.failures and not self.cancelled


async def drain_cleanup(awaitable: Awaitable[Any]) -> Any:
    """Finish one cleanup awaitable despite repeated cancellation."""
    task = asyncio.ensure_future(awaitable)
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
        except BaseException:
            break

    if task.cancelled():
        error = RuntimeError("Cleanup task cancelled itself before completing")
        if interrupted:
            raise asyncio.CancelledError from error
        raise error

    error = task.exception()
    if error is not None:
        raise error
    result = task.result()
    if interrupted:
        raise asyncio.CancelledError
    return result


async def run_cleanup_steps(
    steps: Iterable[tuple[str, Callable[[], Awaitable[Any]]]],
    *,
    logger: Callable[[str, BaseException], None] | None = None,
) -> CleanupReport:
    """Attempt every independent owner, defer cancellation, and collect errors."""
    failures: list[CleanupFailure] = []
    interrupted = False
    for owner, callback in steps:
        try:
            await drain_cleanup(callback())
        except asyncio.CancelledError as error:
            interrupted = True
            failures.append(CleanupFailure(owner, error))
        except BaseException as error:
            failures.append(CleanupFailure(owner, error))
            if logger is not None:
                try:
                    logger(owner, error)
                except Exception:
                    pass
    return CleanupReport(tuple(failures), interrupted)


def raise_cleanup_failures(report: CleanupReport, *, context: str) -> None:
    """Raise a useful aggregate error after all registered owners were attempted."""
    if report.failures:
        summary = ", ".join(
            f"{failure.owner}={type(failure.error).__name__}"
            for failure in report.failures[:12]
        )
        error = RuntimeError(f"{context} reported cleanup failures: {summary}")
        if report.cancelled:
            raise asyncio.CancelledError from error
        raise error
    if report.cancelled:
        raise asyncio.CancelledError
