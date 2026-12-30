"""Regression tests for random Cloudflare Quick Tunnel startup."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_cloud_mode_uses_random_quick_tunnel_with_background_activation():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    ready = source.index("await wait_for(wait_for_api_startup(), timeout=60)")
    candidate = source.index("async def publish_healthy_tunnel", ready)
    candidate_publish = source.index("register_cloudflare_backend_tunnel, tunnel_url, healthy=False", candidate)
    health = source.index('f"{tunnel_url}/health"', candidate_publish)
    activation = source.index("register_cloudflare_backend_tunnel, tunnel_url, healthy=True", health)
    supervisor = source.index("async def supervise_cloudflare_tunnel", activation)
    task = source.index('name="storelimitless-tunnel-supervisor"', supervisor)
    assert ready < candidate < candidate_publish < health < activation < supervisor < task
    assert "start_named_cloudflare_tunnel" not in source
    assert "CLOUDFLARE_TUNNEL_TOKEN" not in source
    assert "CLOUDFLARE_API_PUBLIC_URL" not in source
    assert "await wait_for(read_cloudflare_backend_tunnel_registry" not in source


def test_quick_tunnel_supervisor_recreates_only_after_process_exit():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    monitor = source.split("async def supervise_cloudflare_tunnel", 1)[1].split(
        'if HOST == "LOCAL":', 1
    )[0]
    assert "tunnel_process.poll() is None" in monitor
    assert "start_cloudflare_tunnel" in monitor
    assert "replacement" not in monitor
    assert "publish_healthy_tunnel(tunnel_url)" in monitor
    assert "start_named_cloudflare_tunnel" not in monitor


def test_recovery_discovers_candidate_before_checking_the_previous_tunnel():
    source = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    recovery = source.split("async function recoverTunnel", 1)[1].split(
        "export function installApiFetchRecovery", 1
    )[0]
    assert "initializeApiUrl({force: true})" in recovery
    assert "activeTunnelOrigin !== previousOrigin" in recovery
    assert 'new URL("/health", origin)' in source
    assert 'probeTunnelHealth(activeTunnelOrigin, nativeFetch)' in recovery
    assert 'probeTunnelHealth(activeTunnelOrigin, nativeFetch)' in recovery
    after_discovery = recovery.split('await initializeApiUrl({force: true})', 1)[1]
    assert 'probeTunnelHealth(activeTunnelOrigin, nativeFetch)' in after_discovery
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
    assert "createRoot(rootElement).render(" in entry


def test_upload_retry_probes_existing_backend_before_forced_registry_discovery():
    api = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    direct_upload = api.split("export async function getDirectUploadApiUrl", 1)[1].split(
        "/** Cloudflare gateway responses", 1
    )[0]
    assert "options.force === true && activeTunnelOrigin" in direct_upload
    assert "probeTunnelHealth(currentOrigin" in direct_upload
    assert direct_upload.index("probeTunnelHealth(currentOrigin") < direct_upload.index("initializeApiUrl(options)")









def test_hosted_frontend_mounts_immediately_and_waits_in_fetch_recovery():
    entry = (ROOT / "frontend" / "src" / "main.jsx").read_text(encoding="utf-8")
    api = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    assert "createRoot(rootElement).render(" in entry
    assert "initializeApiUrlUntilReady" not in entry
    recovery = api.split("async function recoverTunnel", 1)[1].split(
        "export function installApiFetchRecovery", 1
    )[0]
    assert "while (true)" in recovery
    assert "initializeApiUrl({force: true})" in recovery
    assert "RECOVERY_INTERVAL_MS" in recovery
    assert "response.status === 503" in api


def test_cloud_and_local_host_configuration_branches_are_mutually_exclusive():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    cloud_start = source.index('        if HOST == "CLOUD":')
    local_branch = source.index('        elif HOST == "LOCAL":', cloud_start)
    unsupported = source.index('raise ValueError(f"Unsupported HOST configuration:', local_branch)
    assert cloud_start < local_branch < unsupported
    assert source.count('        elif HOST == "LOCAL":') == 1





def test_cloud_startup_does_not_wait_for_dns_or_worker_activation():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    cloud = source.split('if HOST == "CLOUD":', 2)[-1].split(
        'if HOST == "LOCAL":', 1
    )[0]
    assert "supervise_cloudflare_tunnel" in cloud
    assert 'name="storelimitless-tunnel-supervisor"' in cloud
    assert "read_cloudflare_backend_tunnel_registry" not in source
    assert "while True:" not in cloud or "while not tunnel_stop.is_set()" in cloud
    assert "Quick Tunnel provisioning and health activation continue in the background" in cloud


def test_discord_gateway_readiness_does_not_block_website_startup():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    startup = source.split("discord_thread.start()", 1)[1].split(
        'endpoints: list[tuple[str, str]]', 1
    )[0]
    assert "discord_thread.start()" not in startup
    assert "while not Discord.ready" not in startup
    assert "continues in background" in startup



def test_cloud_website_startup_does_not_await_tunnel_dns_or_discord_gateway():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    cloud = source.split("async def publish_healthy_tunnel", 1)[1].split(
        'if HOST == "LOCAL":', 1
    )[0]
    supervisor = cloud.split("async def supervise_cloudflare_tunnel", 1)[1]
    assert "tunnel_monitor_task = create_task(" in cloud
    assert "supervise_cloudflare_tunnel()" in cloud
    assert "await to_thread(" in supervisor
    assert "start_cloudflare_tunnel" in supervisor
    assert "await read_cloudflare_backend_tunnel_registry" not in source
    assert "while not Discord.ready" not in source
    assert "HTTP API startup completed; Discord gateway connection continues in background" in source
