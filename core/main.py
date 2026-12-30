"""Application entry point coordinating API, frontend, process-local state, and storage bots."""

from __future__ import annotations

import subprocess
import sys
from ipaddress import IPv4Address
from asyncio import CancelledError, Task, create_task, gather, run, shield, sleep, to_thread, wait_for
from os import environ, execv, kill, replace
from pathlib import Path
from shutil import which
from signal import SIGTERM
from subprocess import DEVNULL, STDOUT, Popen, run as subprocess_run
from tempfile import gettempdir, mkdtemp
from time import monotonic
from threading import Event, Thread
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from fastapi.middleware.cors import CORSMiddleware
from uvicorn import Config, Server

from backend.database.connection import POOL
from backend.server.app import app
from backend.server.frontend import frontend_app
from core.config import HOST, TRANSFER_PATH
from core.storage import Storage, Database
from core.utils import sanitize_sensitive_urls, write_log
from core.utils.process_env import host_process_env
from core.runtime.binaries import start_cloudflare_tunnel
from core.discord_storage import Discord
from core.ingestion.queue import disk_scheduler_running
from backend.server.services.upload_state import shutdown_upload_workers
from core.runtime import get_local_ip, stop_process, ensure_frontend_dependencies, register_cloudflare_backend_tunnel


def _release_port(port: int) -> None:
    """Stop stale processes listening on a StoreLimitless service port before startup."""

    if sys.platform == "win32":
        command = [
            "powershell",
            "-NoProfile",
            "-Command",
            (
                f"$listeners = Get-NetTCPConnection -LocalPort {port} -State Listen "
                "-ErrorAction SilentlyContinue; "
                "foreach ($listener in $listeners) { "
                "if ($listener.OwningProcess -ne $PID) { "
                "Stop-Process -Id $listener.OwningProcess -Force -ErrorAction SilentlyContinue "
                "} }"
            ),
        ]
        subprocess_run(command, stdout=DEVNULL, stderr=DEVNULL, check=False, timeout=10, env=host_process_env())
        return

    fuser = which("fuser")
    if fuser is not None:
        subprocess_run(
            [fuser, "-k", f"{port}/tcp"],
            env=host_process_env(),
            stdout=DEVNULL,
            stderr=DEVNULL,
            check=False,
            timeout=10,
        )
        return

    lsof = which("lsof")
    if lsof is not None:
        result = subprocess_run(
            [lsof, "-ti", f"tcp:{port}"],
            env=host_process_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        for value in result.stdout.split():
            try:
                process_id = int(value)
                kill(process_id, SIGTERM)
            except (ValueError, ProcessLookupError, PermissionError):
                continue
        return

    raise RuntimeError(
        f"Cannot check for an old process using port {port}; install 'fuser' or 'lsof', then run StoreLimitless again."
    )


def _http_ready(url: str) -> bool:
    """Return whether an HTTP endpoint has begun responding successfully."""

    try:
        with urlopen(url, timeout=1) as response:
            return 200 <= response.status < 400
    except HTTPError as error:
        return 200 <= error.code < 400
    except (URLError, TimeoutError, OSError):
        return False


def _read_startup_log(path: Path, line_count: int = 30) -> str:
    """Return the last startup-log lines for a process that failed to start."""

    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-line_count:])
    except OSError:
        return "No startup log was available."


def _schedule_transfer_cleanup() -> None:
    """Move all transfer contents aside and delete them in a detached process."""

    if not TRANSFER_PATH.is_dir():
        return

    try:
        cleanup_root = Path(mkdtemp(prefix=".transfer-cleanup-", dir=TRANSFER_PATH.parent))
    except OSError as error:
        print(f"Could not prepare temporary transfer cleanup: {error}")
        return

    moved_paths: list[Path] = []
    for path in TRANSFER_PATH.iterdir():
        try:
            destination = cleanup_root / path.name
            replace(path, destination)
            moved_paths.append(destination)
        except OSError as error:
            print(f"Could not move temporary data '{path}' out of the transfer directory: {error}")

    if not moved_paths:
        cleanup_root.rmdir()
        return

    cleanup_script = """
import shutil
import sys
from pathlib import Path

for value in sys.argv[1:-1]:
    path = Path(value)
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass

shutil.rmtree(sys.argv[-1], ignore_errors=True)
"""
    process_options: dict[str, object] = {
        "stdin": DEVNULL,
        "stdout": DEVNULL,
        "stderr": DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        process_options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        process_options["start_new_session"] = True

    try:
        Popen(
            [sys.executable, "-c", cleanup_script, *(str(path) for path in moved_paths), str(cleanup_root)],
            **process_options,
        )
    except OSError as error:
        # Staging has already been moved out of the active directory, so a failed
        # cleanup launch cannot slow down shutdown or interfere with the next launch.
        print(f"Temporary transfer data was isolated but could not be cleaned up automatically: {error}")


def _prepare_optional_browser() -> None:
    """Warm up the optional directory renderer without gating server readiness."""
    from core.ingestion.browser import ChromiumSetupCancelled, ensure_playwright_chromium

    try:
        chromium_path = ensure_playwright_chromium()
        write_log("INFO", Database, "PLAYWRIGHT", "server",
                  f"Playwright Chromium is ready: {chromium_path}")
    except ChromiumSetupCancelled:
        return
    except Exception as error:
        write_log("WARNING", Database, "PLAYWRIGHT", "server",
                  "Automatic Chromium setup failed; browser-dependent imports can retry: "
                  f"{type(error).__name__}: {sanitize_sensitive_urls(str(error))[:500]}")


async def main() -> None:
    """Start all StoreLimitless services and cleanly stop them on exit."""

    # Terminal clearing is cosmetic; do not launch a host ncurses binary
    # from a frozen process or emit escape codes into redirected logs.
    if sys.stdout.isatty():
        if sys.platform == "win32":
            subprocess_run("cls", shell=True, check=False, env=host_process_env())
        elif environ.get("TERM", "") not in {"", "dumb"}:
            print("\x1b[2J\x1b[H", end="", flush=True)
    write_log("INFO", Database, "LIFECYCLE", "server", f"Starting StoreLimitless services host={HOST}")
    frozen: bool = bool(getattr(sys, "frozen", False))
    frontend_dir: Path | None = None
    frontend_process: Popen[bytes] | None = None

    if not frozen and HOST != "CLOUD":
        frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
        await to_thread(ensure_frontend_dependencies, cast("Path", frontend_dir))

    frontend_log_path: Path = Path(gettempdir()) / "storelimitless-vite.log"
    frontend_server: Server | None = None
    frontend_task: Task[None] | None = None
    server: Server | None = None
    server_task: Task[None] | None = None
    registration_task: Task[None] | None = None
    tunnel_task: Task[tuple[Popen[str], str]] | None = None
    tunnel_monitor_task: Task[None] | None = None
    tunnel_stop: Event | None = None
    cloudflare_processes: list[Popen[str]] = []
    discord_thread: Thread | None = None
    browser_setup_thread: Thread | None = None
    discord_started: bool = False
    restart_requested: bool = False

    try:
        # The managed Chromium cache and installer are shared with directory
        # imports. A dedicated daemon thread avoids blocking the event loop or
        # asyncio.run()'s default-executor shutdown on an optional download.
        browser_setup_thread = Thread(target=_prepare_optional_browser,
                                      daemon=True, name="storelimitless-chromium-setup")
        browser_setup_thread.start()
        write_log("INFO", Database, "PLAYWRIGHT", "server",
                  "Chromium verification/installation running in background")

        await Storage.initialize_cache()
        write_log("INFO", Database, "LIFECYCLE", "server", "Remote chunk cache initialized")
        # The CDN session belongs to this API event loop, not Discord's bot thread.
        # Keep it alive for all streamed downloads and close it after the API stops.
        await Discord.initialize_download_session()
        discord_thread = Thread(target=Discord.main, daemon=True, name="storelimitless-discord")
        configured_local_ip = environ.get("STORELIMITLESS_LOCAL_IP", "").strip()
        try:
            ip: str = str(IPv4Address(configured_local_ip)) if configured_local_ip else get_local_ip()
        except ValueError as error:
            raise ValueError("STORELIMITLESS_LOCAL_IP must be a valid IPv4 address.") from error

        if HOST == "CLOUD":
            # Bind Uvicorn before starting cloudflared; never publish a URL whose
            # local upstream is still waiting for port 8000 to start.
            api_url = "http://127.0.0.1:8000"
            website_url = "https://storelimitless.vercel.app"
            environ["STORELIMITLESS_API_URL"] = api_url
            environ["VITE_API_URL"] = api_url
            app.add_middleware(
                CORSMiddleware,
                # The hosted frontend sends authenticated file chunks directly to this
                # Quick Tunnel, so its production origin must be allowed here. The stable
                # CDN Worker also redirects public byte-range streams to this tunnel;
                # browsers can send Origin: null on those preflights, so keep null allowed too.
                # Protected endpoints still enforce their bearer/share-token authorization.
                allow_origins=[website_url, "null"],
                allow_credentials=True,
                allow_methods=["*"],
                allow_headers=["*"],
                expose_headers=["Content-Range", "Accept-Ranges", "Content-Length", "Content-Disposition", "ETag", "Retry-After"],
            )

        elif HOST == "LOCAL":
            api_url = f"http://{ip}:8000"
            website_url = f"http://{ip}:5173"
            environ["STORELIMITLESS_API_URL"] = api_url
            environ["VITE_API_URL"] = api_url

            # The frontend is served on port 5173 and the API on port 8000.
            # Trust only loopback and private-network origins plus the actual
            # host's public/private addresses, rather than every internet origin.
            app.add_middleware(
                CORSMiddleware,
                allow_origins=[
                    website_url,
                    "http://localhost:5173",
                    "http://127.0.0.1:5173",
                ],
                allow_origin_regex=(
                    r"^http://(?:localhost|127\.0\.0\.1|"
                    r"10(?:\.\d{1,3}){3}|"
                    r"192\.168(?:\.\d{1,3}){2}|"
                    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|"
                    r"(?:\d{1,3}\.){3}\d{1,3}):5173$"
                ),
                allow_credentials=True,
                allow_methods=["*"],
                allow_headers=["*"],
                expose_headers=["Content-Range", "Accept-Ranges", "Content-Length", "Content-Disposition", "ETag", "Retry-After"],
            )

        else:
            raise ValueError(f"Unsupported HOST configuration: {HOST!r}")

        # Clear a stale process left behind by a previously interrupted launch.
        _release_port(8000)
        # FastAPI lifespan owns the state manager and disk scheduler lifecycle.
        server = Server(Config(
            app,
            lifespan="on",
            host="0.0.0.0",
            port=8000,
            workers=1,
            log_level="warning",
            # Long-lived video streams must not block an intentional shutdown forever.
            timeout_graceful_shutdown=2,
        ))
        server_task = create_task(server.serve(), name="storelimitless-api")

        # Uvicorn can exit without raising when application startup fails.
        # Never register a tunnel or announce readiness in that situation.
        async def wait_for_api_startup() -> None:
            while not server.started:
                if server_task.done():
                    await server_task
                    raise RuntimeError("API exited before startup completed")
                if server.should_exit:
                    raise RuntimeError("API startup failed")
                await sleep(0.05)
            if not disk_scheduler_running():
                raise RuntimeError("API started without an active disk scheduler")

        await wait_for(wait_for_api_startup(), timeout=60)
        write_log("INFO", Database, "LIFECYCLE", "server", "API and disk scheduler ready")

        if HOST == "CLOUD":
            tunnel_stop = Event()
            tunnel_task = create_task(to_thread(
                start_cloudflare_tunnel, api_url, "API", stop_event=tunnel_stop,
            ))
            try:
                api_tunnel, public_api_url = await shield(tunnel_task)
            except CancelledError:
                tunnel_stop.set()
                result = await gather(tunnel_task, return_exceptions=True)
                if result and isinstance(result[0], tuple):
                    stop_process(result[0][0], timeout=2)
                raise
            cloudflare_processes.append(api_tunnel)

            # Publish the new URL as a candidate immediately. The Worker keeps
            # the previous healthy URL active for media redirects until this tunnel
            # passes its public /health check and is explicitly promoted.
            api_url = public_api_url
            environ["STORELIMITLESS_API_URL"] = api_url
            environ["VITE_API_URL"] = api_url

            async def publish_healthy_tunnel(tunnel_url: str) -> None:
                """Publish this process's candidate, then promote it after public health succeeds."""
                candidate_registered = False
                while True:
                    if server_task is None or server_task.done():
                        if server_task is not None:
                            await server_task
                        return

                    if not candidate_registered:
                        candidate_registered = await to_thread(
                            register_cloudflare_backend_tunnel, tunnel_url, healthy=False,
                        )
                        if not candidate_registered:
                            await sleep(1)
                            continue
                        write_log(
                            "INFO", Database, "LIFECYCLE", "server",
                            "New Cloudflare tunnel candidate published immediately; public health verification continues",
                        )

                    if await to_thread(_http_ready, f"{tunnel_url}/health"):
                        if await to_thread(
                            register_cloudflare_backend_tunnel, tunnel_url, healthy=True,
                        ):
                            write_log(
                                "INFO", Database, "LIFECYCLE", "server",
                                "Healthy Cloudflare tunnel activated; hosted clients can switch to the new endpoint",
                            )
                            return

                    # Health propagation and Worker promotion both retry quickly.
                    await sleep(1)

            registration_task = create_task(
                publish_healthy_tunnel(api_url),
                name="storelimitless-tunnel-registration",
            )

            async def monitor_cloudflare_tunnel() -> None:
                """Replace an exited cloudflared child and publish its new Quick Tunnel."""
                nonlocal api_url, registration_task
                current_tunnel_process = api_tunnel
                current_tunnel_url = api_url
                unhealthy_since: float | None = None

                while tunnel_stop is None or not tunnel_stop.is_set():
                    if server_task is None or server_task.done():
                        return

                    if current_tunnel_process.poll() is None:
                        # A Quick Tunnel can remain as a live process while its
                        # public hostname or edge connection stops working. Do not
                        # churn tunnels for a local API failure; only recycle after
                        # the local API is healthy and the public endpoint has been
                        # unreachable continuously for one minute.
                        local_api_ready = await to_thread(
                            _http_ready, "http://127.0.0.1:8000/health",
                        )
                        if not local_api_ready:
                            unhealthy_since = None
                        elif await to_thread(_http_ready, f"{current_tunnel_url}/health"):
                            unhealthy_since = None
                        elif unhealthy_since is None:
                            unhealthy_since = monotonic()
                        elif monotonic() - unhealthy_since >= 60:
                            write_log(
                                "WARNING", Database, "LIFECYCLE", "server",
                                "Cloudflare Quick Tunnel has been unreachable for 60 seconds while the local API is healthy; restarting its process",
                            )
                            await to_thread(stop_process, current_tunnel_process, timeout=2)
                            unhealthy_since = None

                        await sleep(5)
                        continue

                    exit_code = current_tunnel_process.returncode
                    write_log(
                        "WARNING", Database, "LIFECYCLE", "server",
                        f"Cloudflare Tunnel process exited (code={exit_code}); provisioning a replacement",
                    )

                    try:
                        replacement_process, replacement_url = await to_thread(
                            start_cloudflare_tunnel,
                            "http://127.0.0.1:8000",
                            "API",
                            stop_event=tunnel_stop,
                        )
                    except InterruptedError:
                        return
                    except Exception as error:
                        write_log(
                            "WARNING", Database, "LIFECYCLE", "server",
                            f"Could not provision replacement Cloudflare Tunnel ({type(error).__name__}); retrying",
                        )
                        await sleep(1)
                        continue

                    cloudflare_processes.append(replacement_process)
                    current_tunnel_process = replacement_process
                    current_tunnel_url = replacement_url
                    unhealthy_since = None
                    api_url = replacement_url
                    environ["STORELIMITLESS_API_URL"] = api_url
                    environ["VITE_API_URL"] = api_url

                    if registration_task is not None and not registration_task.done():
                        registration_task.cancel()
                        await gather(registration_task, return_exceptions=True)

                    registration_task = create_task(
                        publish_healthy_tunnel(replacement_url),
                        name="storelimitless-tunnel-registration",
                    )
                    write_log(
                        "INFO", Database, "LIFECYCLE", "server",
                        "Replacement Quick Tunnel provisioned; immediate candidate publication and health verification started",
                    )

            tunnel_monitor_task = create_task(
                monitor_cloudflare_tunnel(),
                name="storelimitless-tunnel-monitor",
            )
            # Let candidate publication begin before unrelated startup work continues.
            await sleep(0)
            write_log(
                "INFO", Database, "LIFECYCLE", "server",
                "Quick Tunnel provisioned; candidate publication, health verification, and process monitoring are running in the background",
            )

        if HOST == "LOCAL":
            if frozen:
                frontend_server = Server(Config(
                    frontend_app,
                    host="0.0.0.0",
                    port=5173,
                    log_level="warning",
                    timeout_graceful_shutdown=2,
                ))
                frontend_task = create_task(frontend_server.serve(), name="storelimitless-frontend")

            else:
                if frontend_dir is None:
                    raise RuntimeError("Frontend source directory was not initialized.")

                # The main Python entry point owns the Vite process. Remove an orphaned
                # Vite instance so it cannot serve stale code or bind an unexpected port.
                _release_port(5173)

                frontend_env: dict[str, str] = host_process_env()
                frontend_env["VITE_API_URL"] = api_url
                frontend_env["STORELIMITLESS_API_URL"] = api_url
                frontend_env["BROWSER"] = "none"

                with frontend_log_path.open("w", encoding="utf-8") as frontend_log:
                    frontend_process = Popen(
                        [
                            "npm", "run", "dev", "--",
                            "--host", "0.0.0.0",
                            "--port", "5173",
                            "--strictPort",
                        ],
                        cwd=str(frontend_dir),
                        env=frontend_env,
                        stdout=frontend_log,
                        stderr=STDOUT,
                    )

                # Don't silently continue if Vite crashed or the wrong server owns port 5173.
                for _ in range(60):
                    if frontend_process.poll() is not None:
                        raise RuntimeError(
                            "Vite failed to start. Startup output:\\n"
                            + _read_startup_log(frontend_log_path)
                        )

                    if await to_thread(_http_ready, "http://127.0.0.1:5173/"):
                        break

                    await sleep(0.25)
                else:
                    raise RuntimeError(
                        "Vite did not become ready on port 5173 within 15 seconds. Startup output:\\n"
                        + _read_startup_log(frontend_log_path)
                    )

                print("Frontend   : Vite ready at " + website_url)
                print("Vite API   : " + frontend_env["VITE_API_URL"])
                print("Vite log   : " + str(frontend_log_path))

        discord_thread.start()
        discord_started = True

        try:
            while not Discord.ready:
                if server_task.done():
                    await server_task

                if Discord.startup_error is not None:
                    raise RuntimeError("Discord failed to initialize") from Discord.startup_error

                if discord_started and discord_thread is not None and not discord_thread.is_alive():
                    raise RuntimeError("Discord client stopped before becoming ready")

                await sleep(0.1)

            write_log("INFO", Database, "LIFECYCLE", "server", "API, frontend, and Discord startup completed")
            endpoints: list[tuple[str, str]] = [("FastAPI", api_url)]
            if HOST == "LOCAL":
                endpoints.append(("Local API", "follows the browser hostname on port 8000"))
            if HOST == "CLOUD":
                endpoints.append(("API discovery", "https://cdn.storelimitless.workers.dev/api/current-upstream"))

            endpoints.append(("Website", website_url))

            label_width = max(len(label) for label, _ in endpoints)
            print("\n" + "=" * 50)
            print("Servers started")
            print("=" * 50)
            for label, value in endpoints:
                print(f"{label:<{label_width}} : {value}")
            print("=" * 50 + "\n")
            server_mode: bool = False

            while True:
                try:
                    prompt: str = "" if server_mode else "StoreLimitless> "
                    command: str = (await to_thread(input, prompt)).strip().lower()

                    if command == "server":
                        server_mode = not server_mode

                        if server_mode:
                            print("Server mode enabled. Interactive prompt hidden.")

                        else:
                            print("Interactive prompt restored.")

                    elif command == "restart":
                        print("Restarting StoreLimitless after shutting down its services...")
                        restart_requested = True
                        break

                    elif command in {"exit", "stop"}:
                        print("Shutting down StoreLimitless...")
                        break

                    elif command:
                        print(f"Unknown command: {command}")

                except (EOFError, KeyboardInterrupt):
                    break

        except CancelledError:
            pass

    finally:
        write_log("INFO", Database, "LIFECYCLE", "server", "Shutdown requested; stopping services")
        from core.ingestion.browser import cancel_playwright_setup
        cancel_playwright_setup()

        if server is not None:
            server.should_exit = True

        if frontend_server is not None:
            frontend_server.should_exit = True

        if tunnel_stop is not None:
            tunnel_stop.set()

        if tunnel_monitor_task is not None:
            tunnel_monitor_task.cancel()
            await gather(tunnel_monitor_task, return_exceptions=True)

        if registration_task is not None:
            registration_task.cancel()
            await gather(registration_task, return_exceptions=True)

        if tunnel_task is not None and not tunnel_task.done():
            result = await gather(tunnel_task, return_exceptions=True)
            if result and isinstance(result[0], tuple):
                stop_process(result[0][0], timeout=2)

        background_tasks: list[Task[None]] = [task for task in (server_task, frontend_task) if task is not None]

        if background_tasks:
            await gather(*background_tasks, return_exceptions=True)

        # Fallback for bind/startup failures that never reach ASGI shutdown.
        try:
            await shutdown_upload_workers()
        finally:
            from backend.database.state_store import MemoryManager
            try:
                await wait_for(MemoryManager.close(), timeout=2)
            except Exception as error:
                write_log(
                    "WARNING", Database, "LIFECYCLE", "server",
                    f"Could not close fallback memory state: {type(error).__name__}",
                )

        if browser_setup_thread is not None and browser_setup_thread.is_alive():
            await to_thread(browser_setup_thread.join, 4)
            if browser_setup_thread.is_alive():
                write_log("WARNING", Database, "PLAYWRIGHT", "server",
                          "Browser setup did not stop within the shutdown grace period")

        try:
            await wait_for(Discord.close_download_session(), timeout=5)
        except Exception as error:
            write_log(
                "WARNING",
                Discord,
                "CDN",
                "server",
                f"Could not close the reusable CDN HTTP pool cleanly: {type(error).__name__}: {error}",
            )

        if discord_started and discord_thread is not None:
            try:
                await wait_for(Discord.shutdown(), timeout=3)

            except Exception:
                pass

            discord_thread.join(timeout=3)

        # Release idle PostgreSQL sessions before exit/re-exec. Checked-out
        # connections still finish/rollback in their own context managers.
        close_database_pool = getattr(POOL, "close", None)
        if callable(close_database_pool):
            try:
                await to_thread(close_database_pool, timeout=2)
            except Exception as error:
                write_log("WARNING", Database, "LIFECYCLE", "server",
                          f"Database pool close failed: {type(error).__name__}")

        for process in cloudflare_processes:
            stop_process(process, timeout=2)

        if frontend_process is not None:
            stop_process(frontend_process, timeout=2)

        # Large torrent/YouTube staging folders can contain gigabytes. Move
        # them out atomically and let a detached process delete them after exit.
        _schedule_transfer_cleanup()
        write_log("INFO", Database, "LIFECYCLE", "server", "Service shutdown and transfer cleanup scheduling completed")

    if restart_requested:
        if frozen:
            execv(sys.executable, [sys.executable, *sys.argv[1:]])

        else:
            original_args: list[str] = list(getattr(sys, "orig_argv", []))[1:]

            if not original_args:
                original_args = sys.argv

            execv(sys.executable, [sys.executable, *original_args])


if __name__ == "__main__":
    try:
        run(main())

    except KeyboardInterrupt:
        write_log("INFO", Database, "LIFECYCLE", "server", "Interrupted by keyboard")
    except Exception as error:
        write_log("ERROR", Database, "LIFECYCLE", "server", f"Fatal startup/runtime error: {type(error).__name__}: {sanitize_sensitive_urls(str(error))[:400]}")
        raise
