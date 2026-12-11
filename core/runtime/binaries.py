"""Install and launch required external programs such as FFmpeg and cloudflared."""

from __future__ import annotations

import os
import platform
import shutil
from collections import deque
from os import chmod
from pathlib import Path
from queue import Empty, Full, Queue
from re import Match, search
from subprocess import PIPE, STDOUT, CalledProcessError, Popen, TimeoutExpired, run
from threading import Event, Thread
from time import monotonic, sleep
from urllib import request
from zipfile import ZipFile

from core.config import IS_ANDROID, TRANSFER_PATH
from core.storage import Binaries
from core.utils import write_log
from core.utils.process_env import host_process_env


def get_ffmpeg_path() -> Path:
    """Return FFmpeg's path, installing FFmpeg and FFprobe when either is missing."""

    if IS_ANDROID:
        raise RuntimeError(
            "The Android app does not install desktop FFmpeg/FFprobe packages. "
            "YouTube imports use a muxed format or native AVC/AAC muxing through "
            "Android MediaExtractor and MediaMuxer."
        )

    ffmpeg_executable: str | None = shutil.which("ffmpeg")
    ffprobe_executable: str | None = shutil.which("ffprobe")

    if ffmpeg_executable is not None and ffprobe_executable is not None:
        return Path(ffmpeg_executable)

    system: str = platform.system()

    if system == "Windows":
        ffmpeg_dir: Path = Path.home() / "AppData" / "Local" / "StoreLimitless" / "ffmpeg"
        ffmpeg_path: Path = ffmpeg_dir / "ffmpeg.exe"
        ffprobe_path: Path = ffmpeg_dir / "ffprobe.exe"

        # Prefer a system installation only when both required tools are available.
        if ffmpeg_path.is_file() and ffprobe_path.is_file():
            write_log("INFO", Binaries, "GET_FFMPEG_PATH", "server", f"Using bundled FFmpeg and FFprobe from: {ffmpeg_dir}")
            return ffmpeg_path

        write_log(
            "INFO", Binaries, "GET_FFMPEG_PATH", "server",
            "FFmpeg or FFprobe is missing. Downloading and installing both tools...",
        )
        ffmpeg_dir.mkdir(parents=True, exist_ok=True)
        archive: Path = ffmpeg_dir / "ffmpeg.zip"

        try:
            request.urlretrieve("https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip", archive)

            with ZipFile(archive) as zip_file:
                ffmpeg_files: list[str] = [
                    name for name in zip_file.namelist() if name.endswith("/bin/ffmpeg.exe")
                ]
                ffprobe_files: list[str] = [
                    name for name in zip_file.namelist() if name.endswith("/bin/ffprobe.exe")
                ]

                if not ffmpeg_files or not ffprobe_files:
                    raise RuntimeError("The FFmpeg archive must contain both ffmpeg.exe and ffprobe.exe.")

                with zip_file.open(ffmpeg_files[0]) as source:
                    ffmpeg_path.write_bytes(source.read())

                with zip_file.open(ffprobe_files[0]) as source:
                    ffprobe_path.write_bytes(source.read())
        finally:
            archive.unlink(missing_ok=True)

        if not ffmpeg_path.is_file() or not ffprobe_path.is_file():
            raise RuntimeError(
                "FFmpeg installation did not provide both executables. "
                "Please install FFmpeg and FFprobe manually."
            )

        write_log("INFO", Binaries, "GET_FFMPEG_PATH", "server", f"FFmpeg installed at: {ffmpeg_path}")
        write_log("INFO", Binaries, "GET_FFMPEG_PATH", "server", f"FFprobe installed at: {ffprobe_path}")
        return ffmpeg_path

    if system == "Linux":
        write_log(
            "INFO", Binaries, "GET_FFMPEG_PATH", "server",
            "FFmpeg or FFprobe is missing. Installing the FFmpeg package, which provides both tools...",
        )
        is_root: bool = hasattr(os, "geteuid") and os.geteuid() == 0
        # Avoid hanging a server request on an interactive sudo password prompt.
        apt_prefix: list[str] = [] if is_root else ["sudo", "-n"]

        try:
            run(apt_prefix + ["apt-get", "update"], check=True, timeout=180, env=host_process_env())
            run(apt_prefix + ["apt-get", "install", "-y", "ffmpeg"], check=True, timeout=180, env=host_process_env())

        except (CalledProcessError, FileNotFoundError, TimeoutExpired) as error:
            raise RuntimeError(
                "FFmpeg and FFprobe are required for track-aware streaming, but StoreLimitless "
                "could not install them automatically. Please install them manually by running:\n"
                "sudo apt-get update && sudo apt-get install -y ffmpeg"
            ) from error

        ffmpeg_executable = shutil.which("ffmpeg")
        ffprobe_executable = shutil.which("ffprobe")

        if ffmpeg_executable is None or ffprobe_executable is None:
            raise RuntimeError(
                "The FFmpeg package was installed, but both ffmpeg and ffprobe must be available in PATH."
            )

        write_log("INFO", Binaries, "GET_FFMPEG_PATH", "server", f"FFmpeg available at: {ffmpeg_executable}")
        write_log("INFO", Binaries, "GET_FFMPEG_PATH", "server", f"FFprobe available at: {ffprobe_executable}")
        return Path(ffmpeg_executable)

    raise RuntimeError(
        f"Automatic FFmpeg and FFprobe installation is not supported on {system}. "
        "Please install both tools and make sure they are available in PATH."
    )

def ensure_cloudflared() -> str:
    """Return cloudflared, installing the supported binary when absent."""
    cloudflared: str | None = shutil.which("cloudflared")

    if cloudflared is None:
        system: str = platform.system()
        machine: str = platform.machine().lower()
        cloudflared_dir: Path = (
            Path.home() / "AppData" / "Local" / "StoreLimitless" / "cloudflared"
            if system == "Windows"
            else Path.home() / ".local" / "share" / "StoreLimitless" / "cloudflared"
        )
        executable: str = "cloudflared.exe" if system == "Windows" else "cloudflared"
        cloudflared_path: Path = cloudflared_dir / executable

        if system == "Windows":
            if machine not in ("amd64", "x86_64"):
                raise RuntimeError(f"Automatic Cloudflare installation is not supported for {system} {machine}.")

            download_url: str = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"

        elif system == "Linux":
            architectures: dict[str, str] = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64", "armv7l": "arm"}
            architecture: str | None = architectures.get(machine)

            if architecture is None:
                raise RuntimeError(f"Automatic Cloudflare installation is not supported for {system} {machine}.")

            download_url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{architecture}"

        elif system == "Darwin":
            architectures = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}
            architecture = architectures.get(machine)

            if architecture is None:
                raise RuntimeError(f"Automatic Cloudflare installation is not supported for {system} {machine}.")

            download_url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-{architecture}"

        else:
            raise RuntimeError(f"Automatic Cloudflare installation is not supported on {system}.")

        if not cloudflared_path.is_file():
            write_log("INFO", Binaries, "START_CLOUDFLARE_TUNNEL", "server", "Cloudflare Tunnel is not installed. Downloading it for you...")
            cloudflared_dir.mkdir(parents=True, exist_ok=True)

            try:
                request.urlretrieve(download_url, cloudflared_path)

            except Exception as error:
                cloudflared_path.unlink(missing_ok=True)

                raise RuntimeError(
                    "Cloudflare Tunnel could not be downloaded automatically.\n\n"
                    "Please install it using:\n"
                    "https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/"
                ) from error

        if not cloudflared_path.is_file() or cloudflared_path.stat().st_size == 0:
            raise RuntimeError("Cloudflare Tunnel was downloaded, but the executable is missing or empty.")

        if system != "Windows":
            chmod(cloudflared_path, 0o755)

        cloudflared = str(cloudflared_path)
        write_log("INFO", Binaries, "START_CLOUDFLARE_TUNNEL", "server", f"Cloudflare Tunnel installed at: {cloudflared_path}")


    return cloudflared


def start_cloudflare_tunnel(service_url: str, label: str, *, stop_event: Event | None = None) -> tuple[Popen[str], str]:
    """Retry Quick Tunnel provisioning until a URL is obtained or startup is cancelled."""

    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Tunnel startup cancelled")

    cloudflared: str = ensure_cloudflared()

    if cloudflared is None:
        system: str = platform.system()
        machine: str = platform.machine().lower()
        cloudflared_dir: Path = (
            Path.home() / "AppData" / "Local" / "StoreLimitless" / "cloudflared"
            if system == "Windows"
            else Path.home() / ".local" / "share" / "StoreLimitless" / "cloudflared"
        )
        executable: str = "cloudflared.exe" if system == "Windows" else "cloudflared"
        cloudflared_path: Path = cloudflared_dir / executable

        if system == "Windows":
            if machine not in ("amd64", "x86_64"):
                raise RuntimeError(f"Automatic Cloudflare installation is not supported for {system} {machine}.")

            download_url: str = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"

        elif system == "Linux":
            architectures: dict[str, str] = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64", "armv7l": "arm"}
            architecture: str | None = architectures.get(machine)

            if architecture is None:
                raise RuntimeError(f"Automatic Cloudflare installation is not supported for {system} {machine}.")

            download_url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{architecture}"

        elif system == "Darwin":
            architectures = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}
            architecture = architectures.get(machine)

            if architecture is None:
                raise RuntimeError(f"Automatic Cloudflare installation is not supported for {system} {machine}.")

            download_url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-{architecture}"

        else:
            raise RuntimeError(f"Automatic Cloudflare installation is not supported on {system}.")

        if not cloudflared_path.is_file():
            write_log("INFO", Binaries, "START_CLOUDFLARE_TUNNEL", "server", "Cloudflare Tunnel is not installed. Downloading it for you...")
            cloudflared_dir.mkdir(parents=True, exist_ok=True)

            try:
                request.urlretrieve(download_url, cloudflared_path)

            except Exception as error:
                cloudflared_path.unlink(missing_ok=True)

                raise RuntimeError(
                    "Cloudflare Tunnel could not be downloaded automatically.\n\n"
                    "Please install it using:\n"
                    "https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/"
                ) from error

        if not cloudflared_path.is_file() or cloudflared_path.stat().st_size == 0:
            raise RuntimeError("Cloudflare Tunnel was downloaded, but the executable is missing or empty.")

        if system != "Windows":
            chmod(cloudflared_path, 0o755)

        cloudflared = str(cloudflared_path)
        write_log("INFO", Binaries, "START_CLOUDFLARE_TUNNEL", "server", f"Cloudflare Tunnel installed at: {cloudflared_path}")

    protocol: str = os.environ.get("STORELIMITLESS_CLOUDFLARE_PROTOCOL", "http2").strip().lower()

    if protocol not in {"auto", "http2", "quic"}:
        raise ValueError("STORELIMITLESS_CLOUDFLARE_PROTOCOL must be one of: auto, http2, quic")

    write_log(
        "INFO",
        Binaries,
        "START_CLOUDFLARE_TUNNEL",
        "server",
        f"Using Cloudflare edge protocol: {protocol}",
    )
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Tunnel startup cancelled")

    attempt = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Tunnel startup cancelled")
        attempt += 1
        try:
            return _provision_quick_tunnel_once(cloudflared, protocol, service_url, label, stop_event)
        except (QuickTunnelProvisioningError, TimeoutError) as error:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Tunnel startup cancelled") from error
            write_log(
                "WARNING", Binaries, "START_CLOUDFLARE_TUNNEL", "server",
                f"[Cloudflare:{label}] Attempt {attempt} failed: {error}. Retrying in 5 seconds...",
            )
            # No overall startup deadline or attempt limit. Only one process
            # provisions at a time, and shutdown can interrupt the retry delay.
            if stop_event is None:
                sleep(5)
            elif stop_event.wait(5):
                raise InterruptedError("Tunnel startup cancelled") from error


class QuickTunnelProvisioningError(RuntimeError):
    """A cloudflared attempt exited before obtaining a public URL."""


def _provision_quick_tunnel_once(
    cloudflared: str, protocol: str, service_url: str, label: str, stop_event: Event | None,
) -> tuple[Popen[str], str]:
    from core.runtime import stop_process

    output: Queue[str] = Queue(maxsize=1)
    recent_output: deque[str] = deque(maxlen=40)
    process: Popen[str] = Popen(
        [cloudflared, "tunnel", "--no-autoupdate", "--protocol", protocol, "--url", service_url],
        env=host_process_env(),
        stdout=PIPE,
        stderr=STDOUT,
        text=True,
        bufsize=1,
    )

    def read_output() -> None:
        """Forward tunnel logs and capture the first generated public URL."""

        if process.stdout is None:
            return

        for line in process.stdout:
            recent_output.append(line.rstrip())
            normalized_line: str = line.lower()

            # Browser seeking, media-player retries, and closed client connections can
            # make cloudflared report these expected request cancellations as ERR logs.
            # Suppress only this known transport noise; keep forwarding unrelated errors.
            if (
                "http2: stream closed" in normalized_line
                or (
                    "context canceled" in normalized_line
                    and ("failed to serve incoming request" in normalized_line or "failed to proxy http" in normalized_line)
                )
            ):
                continue

            write_log("INFO", Binaries, "START_CLOUDFLARE_TUNNEL", "server", f"[Cloudflare:{label}] {line.rstrip()}")
            # The provisioning API itself is api.trycloudflare.com. It is not
            # the generated public hostname and must never be accepted as one.
            match: Match[str] | None = search(r"https://(?!api\.)([a-zA-Z0-9-]+\.trycloudflare\.com)", line)

            if match is not None:
                try:
                    output.put_nowait(match.group(0))

                except Full:
                    pass

    reader_thread: Thread = Thread(target=read_output, daemon=True)
    keep_process = False
    try:
        reader_thread.start()
        deadline = monotonic() + 60

        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Tunnel startup cancelled")

            try:
                public_url = output.get(timeout=min(0.5, max(0.01, deadline - monotonic())))
            except Empty:
                public_url = None

            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Tunnel startup cancelled")

            if process.poll() is not None:
                reader_thread.join(timeout=2)
                log_tail = "\n".join(recent_output).strip().lower()
                if "429" in log_tail or "too many requests" in log_tail:
                    raise QuickTunnelProvisioningError("Quick Tunnel provisioning rate-limited (HTTP 429)")
                raise QuickTunnelProvisioningError(
                    f"cloudflared exited before a usable public URL (exit code {process.returncode})"
                )

            if public_url is not None:
                keep_process = True
                return process, public_url

            if monotonic() >= deadline:
                raise TimeoutError(f"No public Cloudflare URL received for {label} within 60 seconds")
    finally:
        if not keep_process:
            # Always reap the unsuccessful attempt before starting another.
            stop_process(process, timeout=2)
            if reader_thread.is_alive():
                reader_thread.join(timeout=2)
            if process.stdout is not None and not reader_thread.is_alive():
                process.stdout.close()


def start_named_cloudflare_tunnel(
    public_hostname: str,
    *,
    token: str = "",
    token_file: str = "",
) -> Popen[str]:
    """Start the account's named Cloudflare Tunnel against the local API."""
    import re
    from pathlib import Path

    if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", public_hostname):
        raise ValueError("VM_TUNNEL_HOSTNAME must be a valid public DNS hostname.")
    token = token.strip()
    token_file = token_file.strip()
    if bool(token) == bool(token_file):
        raise ValueError("Set exactly one of VM_TUNNEL_TOKEN or VM_TUNNEL_TOKEN_FILE.")

    cloudflared = shutil.which("cloudflared")
    if cloudflared is None:
        raise RuntimeError(
            "cloudflared is required for HOST=VM. Install the Cloudflare Tunnel "
            "package on the VM, then restart StoreLimitless."
        )

    command = [
        cloudflared, "tunnel", "--no-autoupdate", "run",
        "--url", "http://127.0.0.1:8000",
    ]
    if token_file:
        token_path = Path(token_file).expanduser()
        if not token_path.is_file():
            raise FileNotFoundError(f"Cloudflare Tunnel token file was not found: {token_path}")
        command.extend(["--token-file", str(token_path)])
    else:
        command.extend(["--token", token])

    process = Popen(
        command,
        env=host_process_env(),
        stdout=PIPE,
        stderr=STDOUT,
        text=True,
        bufsize=1,
    )

    def forward_logs() -> None:
        if process.stdout is None:
            return
        for line in process.stdout:
            lowered = line.lower()
            if "http2: stream closed" in lowered or "context canceled" in lowered:
                continue
            write_log(
                "INFO", Binaries, "START_CLOUDFLARE_NAMED_TUNNEL", "server",
                f"[Cloudflare:VM] {line.rstrip()}",
            )

    Thread(target=forward_logs, daemon=True, name="storelimitless-named-tunnel-logs").start()
    return process

def start_named_cloudflare_tunnel(
    public_hostname: str,
    *,
    token: str = "",
    token_file: str = "",
) -> Popen[str]:
    """Start the account's named Cloudflare Tunnel against the local API."""
    import re
    from pathlib import Path

    if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", public_hostname):
        raise ValueError("VM_TUNNEL_HOSTNAME must be a valid public DNS hostname.")
    token = token.strip()
    token_file = token_file.strip()
    if bool(token) == bool(token_file):
        raise ValueError("Set exactly one of VM_TUNNEL_TOKEN or VM_TUNNEL_TOKEN_FILE.")

    cloudflared = ensure_cloudflared()

    command = [
        cloudflared, "tunnel", "--no-autoupdate", "run",
        "--url", "http://127.0.0.1:8000",
    ]
    if token_file:
        token_path = Path(token_file).expanduser()
        if not token_path.is_file():
            raise FileNotFoundError(f"Cloudflare Tunnel token file was not found: {token_path}")
        command.extend(["--token-file", str(token_path)])
    else:
        command.extend(["--token", token])

    process = Popen(
        command,
        env=host_process_env(),
        stdout=PIPE,
        stderr=STDOUT,
        text=True,
        bufsize=1,
    )

    def forward_logs() -> None:
        if process.stdout is None:
            return
        for line in process.stdout:
            lowered = line.lower()
            if "http2: stream closed" in lowered or "context canceled" in lowered:
                continue
            write_log(
                "INFO", Binaries, "START_CLOUDFLARE_NAMED_TUNNEL", "server",
                f"[Cloudflare:VM] {line.rstrip()}",
            )

    Thread(target=forward_logs, daemon=True, name="storelimitless-named-tunnel-logs").start()
    return process
