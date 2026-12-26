"""Regression tests for healthy-before-publish Quick Tunnel startup."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_cloud_mode_starts_fastapi_before_cloudflare_tunnel():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    ready = source.index("await wait_for(wait_for_api_startup(), timeout=60)")
    tunnel = source.index("start_cloudflare_tunnel, api_url", ready)
    assert ready < tunnel


def test_public_health_and_registry_registration_retry_in_the_background():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    task = source.index("async def publish_healthy_tunnel")
    health = source.index('await to_thread(_http_ready, f"{api_url}/health")', task)
    register = source.index("register_cloudflare_backend_tunnel, api_url", health)
    scheduled = source.index("registration_task = create_task(", register)
    assert task < health < register < scheduled
    assert 'name="storelimitless-healthy-tunnel-registration"' in source
    assert "within 30 seconds" not in source


def test_frontend_process_is_initialized_before_host_mode_branches():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    initialized = source.index("frontend_process: Popen[bytes] | None = None")
    local_branch = source.index('if not frozen and HOST != "CLOUD":')
    cleanup = source.rindex("if frontend_process is not None:")
    assert initialized < local_branch < cleanup


def test_recovery_skips_the_same_failed_endpoint():
    source = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    recovery = source.split("async function recoverTunnel", 1)[1].split(
        "export function installApiFetchRecovery", 1
    )[0]
    assert "candidate !== failedOrigin" in recovery
    assert "RECOVERY_INTERVAL_MS = TUNNEL_DISCOVERY_MIN_INTERVAL_MS" in source
    assert "TUNNEL_DISCOVERY_MIN_INTERVAL_MS = 1000" in source
    assert "RECOVERY_WINDOW_MS = 12000" in source


def test_endpoint_discovery_refreshes_while_a_tab_is_open():
    source = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    assert "TUNNEL_REFRESH_INTERVAL_MS = 15000" in source
