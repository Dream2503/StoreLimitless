"""Create and configure the StoreLimitless API application."""

from __future__ import annotations

import os
import hmac
import sys
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.database.state_store import MemoryManager
from backend.database.memory_state import StateLockError
from backend.server.routers import auth, public
from core.config import HOST, ORIGIN_AUTH_SECRET
from core.storage import Database
from core.utils import reset_log_context, sanitize_sensitive_urls, set_log_context, write_log


class VMOriginAuthMiddleware:
    """Require the Worker-shared secret for VM API and WebDAV traffic.

    The gate is intentionally inactive until STORELIMITLESS_ORIGIN_SECRET is set.
    This lets the backend commit land before the Worker secret is installed.
    """

    _header = "x-storelimitless-origin-secret"

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path", ""))
        protected = (
            scope.get("type") == "http"
            and HOST == "VM"
            and bool(ORIGIN_AUTH_SECRET)
            and path.startswith(("/api", "/auth", "/webdav"))
            and path != "/health"
        )
        if not protected:
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        supplied = headers.get(self._header.encode("latin-1"), b"").decode("latin-1")
        if not hmac.compare_digest(supplied, ORIGIN_AUTH_SECRET):
            response = JSONResponse(
                {"detail": "Origin authentication required"},
                status_code=401,
                headers={"Cache-Control": "no-store", "WWW-Authenticate": "Origin-Secret"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


class RequestFlowLoggingMiddleware:
    """Log HTTP requests without wrapping or buffering streaming responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id: str = uuid4().hex[:12]
        context_token = set_log_context(request_id)
        started_at: float = perf_counter()
        status_code: int = 500
        request_error_logged: bool = False
        method: str = str(scope.get("method", ""))

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Request-ID", request_id)
            await send(message)

        try:
            # Pure ASGI middleware keeps the original StreamingResponse body
            # iterator and disconnect lifecycle intact. BaseHTTPMiddleware's
            # call_next wrapper is unnecessary for request logging and adds an
            # extra stream boundary to large ZIP/media responses.
            await self.app(scope, receive, send_with_request_id)

        except Exception as error:
            route = scope.get("route")
            route_path: str = getattr(route, "path", "<unmatched>")
            safe_error: str = sanitize_sensitive_urls(str(error))[:300]
            write_log(
                "ERROR",
                Database,
                "HTTP",
                "anonymous",
                f"request raised method={method} route={route_path} "
                f"error={type(error).__name__}: {safe_error}",
            )
            request_error_logged = True
            raise

        finally:
            route = scope.get("route")
            route_path = getattr(route, "path", "<unmatched>")
            duration_ms: float = (perf_counter() - started_at) * 1000
            # Include the complete streaming lifetime in request timing. Routine
            # successes stay quiet; failures and slow calls remain visible.
            auth_handled_routes = {
                "/login", "/auth/login", "/register", "/auth/register", "/logout", "/auth/logout",
            }
            should_log: bool = (
                status_code >= 500
                or (status_code in {401, 403} and route_path not in auth_handled_routes)
                or duration_ms >= 1000
            )
            if should_log and not request_error_logged:
                level: str = (
                    "ERROR" if status_code >= 500
                    else "WARNING" if status_code in {401, 403}
                    else "INFO"
                )
                write_log(
                    level,
                    Database,
                    "HTTP",
                    "anonymous",
                    f"request completed method={method} route={route_path} "
                    f"status={status_code} duration_ms={duration_ms:.1f}",
                )
            reset_log_context(context_token)


def validate_single_process_backend() -> None:
    """Reject deployment settings that would isolate process-local job state."""
    if "gunicorn" in sys.modules or any(
        module_name.startswith("gunicorn.") for module_name in sys.modules
    ):
        raise RuntimeError(
            "StoreLimitless must be started with its supported single-process Uvicorn entry point; "
            "Gunicorn workers are not supported by process-local job state."
        )

    configured_workers = os.environ.get("WEB_CONCURRENCY", "").strip()
    if configured_workers and configured_workers != "1":
        raise RuntimeError(
            "StoreLimitless requires WEB_CONCURRENCY=1; "
            "multiple backend workers cannot share in-memory jobs, sessions, progress, or locks."
        )

    from multiprocessing import current_process

    if current_process().name != "MainProcess":
        raise RuntimeError(
            "StoreLimitless requires exactly one backend process; "
            "non-main worker processes cannot share process-local state."
        )


@asynccontextmanager
async def lifespan(application: FastAPI):
    from core.ingestion.sources import warm_torrent_metadata_discovery, close_torrent_metadata_discovery
    from core.ingestion.queue import start_disk_scheduler, stop_disk_scheduler
    from backend.server.services.upload_state import shutdown_upload_workers

    # Validate standard hosting worker configuration before initializing transient state.
    validate_single_process_backend()

    try:
        await MemoryManager.initialize()
        write_log("INFO", Database, "LIFECYCLE", "server",
                  "Process-local state manager initialized; transient state starts empty")
        await start_disk_scheduler()
        try:
            # DHT bootstrap happens on native threads while the server is idle.
            # Android without libtorrent simply skips this optional initialization.
            warm_torrent_metadata_discovery()
        except Exception as error:
            write_log("WARNING", Database, "TORRENT", "server",
                      f"Could not prewarm torrent discovery: {type(error).__name__}")
        yield
    finally:
        try:
            await shutdown_upload_workers()
        finally:
            try:
                close_torrent_metadata_discovery()
            finally:
                try:
                    await stop_disk_scheduler()
                finally:
                    await MemoryManager.close()


app: FastAPI = FastAPI(lifespan=lifespan)
app.add_middleware(RequestFlowLoggingMiddleware)
app.add_middleware(VMOriginAuthMiddleware)

# Contended in-process state locks are recoverable. Return an explicit
# retryable response rather than an uncaught ASGI error.
async def state_store_busy(request: Request, error: Exception) -> JSONResponse:
    del request
    if not isinstance(error, StateLockError):
        raise error
    return JSONResponse(
        {"detail": "Server state temporarily busy; retry the request", "retryable": True},
        status_code=503, headers={"Retry-After": "2"},
    )

app.add_exception_handler(StateLockError, state_store_busy)


app.include_router(auth)
app.include_router(public)


@app.get("/health", include_in_schema=False)
async def backend_health() -> dict[str, str]:
    """Unauthenticated readiness probe for hosted-first Android startup."""
    from asyncio import wait_for
    from core.ingestion.queue import disk_scheduler_running

    try:
        if not disk_scheduler_running():
            raise RuntimeError("Disk scheduler not ready")
        if not await wait_for(MemoryManager.ping(), timeout=2):
            raise RuntimeError("Process-local state not ready")
    except Exception:
        raise HTTPException(status_code=503, detail="Backend not ready")
    return {"service": "StoreLimitless", "status": "ok"}
