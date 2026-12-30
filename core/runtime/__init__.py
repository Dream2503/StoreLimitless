"""Process lifecycle and local network discovery."""
from __future__ import annotations

from pathlib import Path
from shutil import which
from socket import AF_INET, SOCK_DGRAM, socket
from subprocess import Popen, TimeoutExpired, run as subprocess_run

from core.utils.process_env import host_process_env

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
