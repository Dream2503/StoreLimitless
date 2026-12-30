"""Serve the built frontend and inject its runtime API URL configuration."""

import json
import re
import sys
from os import environ
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request

from core.config import HOST
from fastapi.responses import FileResponse
from fastapi.responses import Response, RedirectResponse

BASE_DIR: Path = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))

FRONTEND_DIR: Path = Path(
    environ.get("STORELIMITLESS_FRONTEND_DIR", str(BASE_DIR / "frontend" / "dist"))
).expanduser().resolve()
INDEX_FILE: Path = FRONTEND_DIR / "index.html"

frontend_app: FastAPI = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@frontend_app.get("/config.js")
async def runtime_config(request: Request) -> Response:
    """Return the API URL for the hostname the browser used to open this LOCAL app."""

    hostname = request.url.hostname or "127.0.0.1"
    if ":" in hostname:
        hostname = f"[{hostname.strip('[]')}]"
    if HOST == "CLOUD":
        # Caddy preserves the public Host (including :8000). Use it so
        # runtime API URLs always point to the exact VM origin serving this UI.
        port = request.url.port or 8000
        api_url = f"https://{hostname}:{port}"
    else:
        api_url = f"{request.url.scheme}://{hostname}:8000"

    return Response(
        content=f"window.STORELIMITLESS_CONFIG = {json.dumps({'API_URL': api_url, 'HOST_MODE': HOST})};",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


@frontend_app.api_route("/s/{share_id}", methods=["GET", "HEAD"])
async def shared_file(request: Request, share_id: str) -> Response:
    """Serve the SPA to browsers and a seekable media URL to other clients."""
    accepts_html = "text/html" in request.headers.get("accept", "").lower()
    is_vlc = "vlc" in request.headers.get("user-agent", "").lower()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", share_id):
        raise HTTPException(status_code=404, detail="Invalid share link")
    headers = {"Cache-Control": "private, no-store", "Vary": "Accept, Range, User-Agent"}
    if accepts_html and not request.headers.get("range") and not is_vlc:
        if not INDEX_FILE.is_file():
            raise HTTPException(status_code=500, detail="Frontend build not found")
        return FileResponse(INDEX_FILE, headers=headers)
    hostname = request.url.hostname or "127.0.0.1"
    if ":" in hostname:
        hostname = f"[{hostname.strip('[]')}]"
    if HOST == "CLOUD":
        base = f"https://{hostname}:{request.url.port or 8000}"
    else:
        base = f"{request.url.scheme}://{hostname}:8000"
    return RedirectResponse(f"{base}/public/stream/{share_id}?external=1", status_code=307, headers=headers)


@frontend_app.get("/{path:path}")
async def serve_frontend(path: str = "") -> FileResponse:
    """Serve an existing frontend asset or fall back to the SPA entry point."""

    if not INDEX_FILE.is_file():
        raise HTTPException(status_code=500, detail="Frontend build not found")

    requested_file: Path = (FRONTEND_DIR / path).resolve()

    if not requested_file.is_relative_to(FRONTEND_DIR):
        raise HTTPException(status_code=404, detail="Not found")

    if requested_file.is_file():
        return FileResponse(requested_file)

    return FileResponse(INDEX_FILE)
