"""Regression tests for healthy-before-publish Quick Tunnel startup."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_cloud_mode_starts_fastapi_before_cloudflare_tunnel():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    ready = source.index("await wait_for(wait_for_api_startup(), timeout=60)")
    tunnel = source.index("start_cloudflare_tunnel, api_url", ready)
    health = source.index("public_api_url}/health", tunnel)
    register = source.index("register_cloudflare_backend_tunnel, public_api_url", health)
    assert ready < tunnel < health < register


def test_tunnel_registration_is_synchronous_after_public_health():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    assert 'name="storelimitless-tunnel-registration"' not in source
    assert "Healthy Cloudflare tunnel registered" in source


def test_recovery_skips_the_same_failed_endpoint():
    source = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    recovery = source.split("async function recoverTunnel", 1)[1].split(
        "export function installApiFetchRecovery", 1
    )[0]
    assert "candidate !== failedOrigin" in recovery
    assert "RECOVERY_INTERVAL_MS = 350" in source
    assert "RECOVERY_WINDOW_MS = 12000" in source


def test_endpoint_discovery_refreshes_while_a_tab_is_open():
    source = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    assert "TUNNEL_REFRESH_INTERVAL_MS = 15000" in source
