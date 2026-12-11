"""Process lifecycle, network discovery and Cloudflare tunnel registration."""
from __future__ import annotations

import json
from pathlib import Path
from shutil import which
from socket import AF_INET, SOCK_DGRAM, socket
from subprocess import Popen, TimeoutExpired, run as subprocess_run
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request as URLRequest, build_opener

from core.registration_auth import derive_registration_key
from core.utils import write_log
from core.utils.process_env import host_process_env
from core.utils.env import SECRET_KEY

def get_local_ip() -> str:
    """Discover the preferred outbound interface address, falling back offline safely."""

    try:
        with socket(AF_INET, SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return str(sock.getsockname()[0])

    except OSError:
        return "127.0.0.1"


def stop_process(process: Popen[bytes] | Popen[str], timeout: int | float = 5) -> None:
    """Terminate a child process, escalating to kill if graceful shutdown times out."""

    if process.poll() is not None:
        return

    process.terminate()

    try:
        process.wait(timeout=timeout)

    except TimeoutExpired:
        process.kill()
        process.wait()


def ensure_frontend_dependencies(frontend_dir: Path) -> None:
    """Install frontend dependencies when the generated node_modules are absent."""

    package_json: Path = frontend_dir / "package.json"
    package_lock: Path = frontend_dir / "package-lock.json"
    vite_package: Path = frontend_dir / "node_modules" / "vite" / "package.json"

    if not package_json.is_file():
        raise FileNotFoundError(f"Frontend package.json was not found: {package_json}")

    if vite_package.is_file():
        return

    npm: str | None = which("npm")

    if npm is None:
        raise RuntimeError("npm is required to install frontend dependencies. Install Node.js and npm, then restart.")

    command: list[str] = [npm, "ci"] if package_lock.is_file() else [npm, "install"]
    print("Frontend dependencies are missing. Installing them before startup...")
    print(f"Running: {' '.join(command)}")
    subprocess_run(command, cwd=frontend_dir, check=True, env=host_process_env())

    if not vite_package.is_file():
        raise RuntimeError("Frontend dependency installation finished, but Vite was not found in node_modules.")

    print("Frontend dependencies are ready.")


class _NoRegistrationRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _safe_registration_body(body: bytes) -> str:
    """Return a bounded response excerpt with URLs and credentials redacted."""
    from core.utils import sanitize_sensitive_urls

    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return "<empty response body>"
    return sanitize_sensitive_urls(text)[:500]


def register_cloudflare_backend_tunnel(api_url: str) -> bool:
    """Register and read-after-write verify the active Quick Tunnel."""
    from core.storage import BackEnd

    expected_url = api_url.rstrip("/")
    endpoint = "https://cdn.storelimitless.workers.dev"
    write_log("INFO", BackEnd, "REGISTER CLOUDFLARE BACKEND TUNNEL", "",
              f"New Cloudflare Quick Tunnel generated: {expected_url}")

    try:
        request = URLRequest(
            endpoint + "/api/register",
            data=json.dumps({"url": expected_url}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {derive_registration_key(SECRET_KEY)}",
                "User-Agent": "StoreLimitless-Backend/1.0",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        with build_opener(_NoRegistrationRedirect()).open(request, timeout=15) as response:
            status = response.status
            body = response.read(4096)
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if status != 200 or not isinstance(payload, dict) or payload.get("registered") is not True:
            write_log("ERROR", BackEnd, "REGISTER CLOUDFLARE BACKEND TUNNEL", "",
                      f"Registration POST returned HTTP {status}; response={_safe_registration_body(body)}")
            return False

        # A successful authenticated POST proves the deployed Worker accepted
        # the backend-derived credential. Never log either credential value.
        write_log("INFO", BackEnd, "REGISTER CLOUDFLARE BACKEND TUNNEL", "",
                  "Worker accepted the derived registration credential; credential values were not logged.")

        verify_request = URLRequest(
            endpoint + "/api/current-upstream",
            headers={"User-Agent": "StoreLimitless-Backend/1.0", "Accept": "application/json"},
            method="GET",
        )
        verify_status = 0
        verify_body = b""
        # KV replication is eventually consistent across Cloudflare locations.
        # Poll long enough for its documented propagation window instead of
        # treating an immediate stale edge read as a failed write.
        for check in range(1, 16):
            try:
                with build_opener(_NoRegistrationRedirect()).open(verify_request, timeout=10) as response:
                    verify_status = response.status
                    verify_body = response.read(4096)
            except HTTPError as exc:
                verify_status = exc.code
                verify_body = exc.read(4096)
                exc.close()
            try:
                registered = json.loads(verify_body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                registered = None
            actual_url = registered.get("api_url") if isinstance(registered, dict) else None
            if verify_status == 200 and actual_url == expected_url:
                write_log("INFO", BackEnd, "REGISTER CLOUDFLARE BACKEND TUNNEL", "",
                          f"Verified Cloudflare registry points to the newly generated tunnel: {expected_url}")
                return True
            if check < 15:
                write_log("INFO", BackEnd, "REGISTER CLOUDFLARE BACKEND TUNNEL", "",
                          f"Registry read-after-write check {check}/15 has not propagated yet; retrying in 5 seconds.")
                sleep(5)

        write_log("ERROR", BackEnd, "REGISTER CLOUDFLARE BACKEND TUNNEL", "",
                  f"Registry verification failed after 75 seconds: HTTP {verify_status}; "
                  f"response={_safe_registration_body(verify_body)}")
        return False
    except HTTPError as exc:
        body = exc.read(4096)
        write_log("ERROR", BackEnd, "REGISTER CLOUDFLARE BACKEND TUNNEL", "",
                  f"Cloudflare registration request returned HTTP {exc.code}; "
                  f"response={_safe_registration_body(body)}")
        exc.close()
    except (URLError, TimeoutError, OSError, ValueError, RuntimeError) as exc:
        from core.utils import sanitize_sensitive_urls
        write_log("ERROR", BackEnd, "REGISTER CLOUDFLARE BACKEND TUNNEL", "",
                  f"Cloudflare registration failed ({type(exc).__name__}): "
                  f"{sanitize_sensitive_urls(str(exc))[:500]}")
    return False
