"""Regression tests for persistent Cloudflare Named Tunnel startup."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_cloud_mode_uses_a_persistent_named_tunnel():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    ready = source.index("await wait_for(wait_for_api_startup(), timeout=60)")
    tunnel = source.index("start_named_cloudflare_tunnel,", ready)
    health = source.index('f"{public_api_url}/health"', tunnel)
    activation = source.index("register_cloudflare_backend_tunnel, public_api_url, healthy=True", health)
    startup_log = source.index("Persistent Cloudflare Named Tunnel is healthy", activation)
    assert ready < tunnel < health < activation < startup_log
    cloud = source[source.index('if HOST == "CLOUD":'):source.index('if HOST == "LOCAL":', source.index('if HOST == "CLOUD":'))]
    assert "start_cloudflare_tunnel" not in cloud
    assert "CLOUDFLARE_TUNNEL_TOKEN" in cloud
    assert "CLOUDFLARE_API_PUBLIC_URL" in cloud


def test_named_tunnel_watchdog_reconnects_without_changing_hostname():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    monitor = source.split("async def monitor_cloudflare_tunnel", 1)[1].split(
        'if HOST == "LOCAL":', 1
    )[0]
    assert "api_tunnel.poll()" in monitor
    assert "start_named_cloudflare_tunnel" in monitor
    assert "public_url=public_api_url" in monitor
    assert "replacement_url" not in monitor


def test_named_tunnel_runner_requires_token_and_public_hostname():
    source = (ROOT / "core" / "runtime" / "binaries.py").read_text(encoding="utf-8")
    runner = source.split("def start_named_cloudflare_tunnel", 1)[1].split(
        "class QuickTunnelProvisioningError", 1
    )[0]
    assert "tunnel_token" in runner
    assert "public_url" in runner
    assert '"run", "--token", token' in runner
    assert "Registered tunnel connection" in runner


def test_recovery_discovers_candidate_before_checking_the_previous_tunnel():
    source = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    recovery = source.split("async function recoverTunnel", 1)[1].split(
        "export function installApiFetchRecovery", 1
    )[0]
    assert "candidate !== STABLE_API_PROXY_ORIGIN" in recovery
    assert 'new URL("/health", origin)' in source
    assert 'probeTunnelHealth(existingOrigin, nativeFetch)' in recovery
    assert 'probeTunnelHealth(candidate, nativeFetch)' in recovery
    assert recovery.index('initializeApiUrl({force: true})') < recovery.index('probeTunnelHealth(existingOrigin, nativeFetch)')
    assert "RECOVERY_INTERVAL_MS = TUNNEL_DISCOVERY_MIN_INTERVAL_MS" in source
    assert "TUNNEL_DISCOVERY_MIN_INTERVAL_MS = 1000" in source
    assert "while (true)" in recovery
    assert "RECOVERY_WINDOW_MS" not in source


def test_discovery_health_checks_candidate_before_switching():
    source = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    discovery = source.split("export async function initializeApiUrl", 1)[1].split(
        "/**\n * Resolve the API origin for browser-file chunks", 1
    )[0]
    assert "payload?.active_api_url" in discovery
    assert "await probeTunnelHealth(candidateOrigin, probeFetch)" in discovery
    assert discovery.index("await probeTunnelHealth(candidateOrigin, probeFetch)") < discovery.index("API_URL = candidateOrigin")
    assert "nativeFetchForRecovery = nativeFetch" in source


def test_tunnel_registry_is_not_polled_while_the_api_is_healthy():
    api = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    entry = (ROOT / "frontend" / "src" / "main.jsx").read_text(encoding="utf-8")
    assert "TUNNEL_REFRESH_INTERVAL_MS = 0" in api
    assert "window.setInterval" not in entry
    assert "visibilitychange" not in entry
    assert "pageshow" not in entry
    assert "await initializeApiUrl();" in entry


def test_upload_retry_probes_existing_backend_before_forced_registry_discovery():
    api = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    direct_upload = api.split("export async function getDirectUploadApiUrl", 1)[1].split(
        "/** Cloudflare gateway responses", 1
    )[0]
    assert "options.force === true && activeTunnelOrigin" in direct_upload
    assert "probeTunnelHealth(currentOrigin" in direct_upload
    assert direct_upload.index("probeTunnelHealth(currentOrigin") < direct_upload.index("initializeApiUrl(options)")



def test_cloudflare_child_process_is_monitored_and_reprovisioned():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    monitor = source.split("async def monitor_cloudflare_tunnel", 1)[1].split(
        'if HOST == "LOCAL":', 1
    )[0]
    assert "current_tunnel_process.poll()" in monitor
    # DNS publication can take several minutes for newly-created Quick Tunnels.
    # Never kill a still-running connector just because its candidate /health is not
    # reachable yet; doing so creates a new hostname and resets DNS propagation.
    assert "current_tunnel_process.poll() is None" in monitor
    assert "await sleep(5)" in monitor
    assert "unhealthy_since" not in monitor
    assert "current_tunnel_url" not in monitor
    assert "_http_ready" not in monitor
    assert "stop_process(current_tunnel_process" not in monitor
    assert "start_cloudflare_tunnel" in monitor
    assert "replacement_url" in monitor
    assert "publish_healthy_tunnel(replacement_url)" in monitor
    assert 'name="storelimitless-tunnel-monitor"' in source
    assert "tunnel_monitor_task.cancel()" in source
    assert "tunnel_stop.set()" in source
