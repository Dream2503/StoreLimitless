"""Regression checks for the fixed VM origin and workers.dev gateway."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_cloud_mode_uses_the_fixed_workers_dev_gateway_without_tunnel_startup():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    assert 'api_url = "https://cdn.storelimitless.workers.dev"' in source
    assert "start_cloudflare_tunnel" not in source
    assert "register_cloudflare_backend_tunnel" not in source
    assert "trycloudflare.com" not in source
    assert "cloudflared" not in source


def test_cloud_mode_exposes_only_the_private_fastapi_listener():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    setup = (ROOT / "scripts" / "internal" / "setup-vm-origin.sh").read_text(encoding="utf-8")
    assert 'api_bind_host = "127.0.0.1"' in source
    assert "api_bind_port = 8001" in source
    assert "Caddy HTTPS :8000 -> loopback :8001" in source
    assert "frontend_bind_port = 5174" not in source
    assert ":5173" not in setup
    assert "ufw allow 5173/tcp" not in setup


def test_cloud_mode_uses_vercel_and_does_not_build_or_start_the_frontend():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    assert 'website_url = "https://storelimitless.vercel.app"' in source
    assert 'if not frozen and HOST == "LOCAL":' in source
    assert 'if HOST == "CLOUD" and not frozen:' not in source
    assert '["npm", "run", "build"]' not in source
    assert "storelimitless-cloud-frontend" not in source
    assert "API and Discord startup completed" in source


def test_runtime_has_no_quick_tunnel_provisioner_or_registry_registration():
    binaries = (ROOT / "core" / "runtime" / "binaries.py").read_text(encoding="utf-8")
    runtime = (ROOT / "core" / "runtime" / "__init__.py").read_text(encoding="utf-8")
    assert "cloudflared" not in binaries
    assert "start_cloudflare_tunnel" not in binaries
    assert "register_cloudflare_backend_tunnel" not in runtime
    assert "TUNNEL_REGISTRATION_KEY" not in runtime


def test_cloud_builds_exclude_the_frontend_bundle():
    source = (ROOT / "scripts" / "internal" / "build-desktop.sh").read_text(encoding="utf-8")
    spec = (ROOT / "storelimitless-backend.spec").read_text(encoding="utf-8")
    assert 'local include_frontend=0' in source
    assert '[[ "$host" == "LOCAL" ]] && include_frontend=1' in source
    assert "Build frontend assets only for LOCAL executables" in source
    assert '"1" if EXPECTED_HOST == "LOCAL" else "0"' in spec


def test_frontend_uses_worker_gateway_and_existing_vercel_deployment():
    api = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    worker = (ROOT / "backend" / "cloudflare" / "worker.mjs").read_text(encoding="utf-8")
    deploy = (ROOT / "scripts" / "internal" / "deploy-cloudflare.py").read_text(encoding="utf-8")
    assert 'export const STABLE_API_PROXY_ORIGIN = "https://cdn.storelimitless.workers.dev"' in api
    assert 'const VERCEL_FRONTEND_ORIGIN = "https://storelimitless.vercel.app"' in worker
    assert "VM_FRONTEND_ORIGIN" not in worker
    assert "VM_FRONTEND_ORIGIN" not in deploy
    assert 'name": "VM_API_ORIGIN"' in deploy
    assert 'name": "ORIGIN_AUTH_TOKEN"' in deploy
    assert "trycloudflare.com" not in api
    assert "TUNNEL_DISCOVERY_URL" not in api
    assert "shouldStartTunnelDiscovery" not in api
    assert "fetch(" not in api


def test_android_uses_worker_gateway_as_hosted_backend_and_frontend():
    source = (
        ROOT / "android" / "app" / "src" / "main" / "java"
        / "com" / "storelimitless" / "mobile" / "BackendSelection.kt"
    ).read_text(encoding="utf-8")
    assert 'private const val HOSTED_FRONTEND = "https://cdn.storelimitless.workers.dev"' in source
    assert "validatedGateway" in source
    assert "validatedTunnel" not in source
    assert "trycloudflare.com" not in source

def test_cloudflare_worker_deploy_reads_api_key_from_local_env_without_export():
    source = (ROOT / "scripts" / "internal" / "deploy-cloudflare.py").read_text(encoding="utf-8")
    assert '"CLOUDFLARE_API_KEY"' in source
    assert 'ENV_FILE = ROOT / "core" / "utils" / "env.py"' in source
    assert "read_local_settings()" in source
    assert "CLOUDFLARE_API_TOKEN" not in source
    assert 'headers["X-Auth-Key"] = CLOUDFLARE_API_KEY' in source
    assert 'headers["Authorization"] = "Bearer " + CLOUDFLARE_API_KEY' in source
