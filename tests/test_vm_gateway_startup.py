"""Regression checks for direct-to-VM CLOUD hosting."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_cloud_mode_uses_a_direct_vm_origin_without_proxy_or_tunnel():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    assert 'STORELIMITLESS_VM_PUBLIC_IP", "129.203.43.21"' in source
    assert 'default_origin = f"https://' in source
    assert "cdn.storelimitless.workers.dev" not in source
    assert "storelimitless.vercel.app" not in source
    assert "start_cloudflare_tunnel" not in source
    assert "register_cloudflare_backend_tunnel" not in source
    assert "trycloudflare.com" not in source
    assert "cloudflared" not in source


def test_cloud_mode_exposes_only_the_private_fastapi_listener():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    setup = (ROOT / "scripts" / "internal" / "setup-vm-origin.sh").read_text(encoding="utf-8")
    assert 'api_bind_host = "127.0.0.1"' in source
    assert "api_bind_port = 8001" in source
    assert 'direct HTTPS :8000 -> Caddy -> loopback :8001' in source
    assert "frontend_bind_port = 5174" not in source
    assert ":5173" not in setup
    assert "ufw allow 5173/tcp" not in setup


def test_cloud_serves_the_bundled_frontend_from_the_single_fastapi_process():
    source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    app = (ROOT / "backend" / "server" / "app.py").read_text(encoding="utf-8")
    frontend = (ROOT / "backend" / "server" / "frontend.py").read_text(encoding="utf-8")
    assert 'if not frozen and HOST == "LOCAL":' in source
    assert 'if HOST == "CLOUD":' in app
    assert 'app.mount("/", frontend_app, name="web-frontend")' in app
    assert "CLOUD" in frontend
    assert "STORELIMITLESS_PUBLIC_ORIGIN" in source
    assert "storelimitless-cloud-frontend" not in source
    assert "API and Discord startup completed" in source


def test_runtime_has_no_quick_tunnel_provisioner_or_registry_registration():
    binaries = (ROOT / "core" / "runtime" / "binaries.py").read_text(encoding="utf-8")
    runtime = (ROOT / "core" / "runtime" / "__init__.py").read_text(encoding="utf-8")
    assert "cloudflared" not in binaries
    assert "start_cloudflare_tunnel" not in binaries
    assert "register_cloudflare_backend_tunnel" not in runtime
    assert "TUNNEL_REGISTRATION_KEY" not in runtime


def test_cloud_builds_embed_the_frontend_without_starting_a_second_server():
    source = (ROOT / "scripts" / "internal" / "build-desktop.sh").read_text(encoding="utf-8")
    root_build = (ROOT / "build.sh").read_text(encoding="utf-8")
    spec = (ROOT / "storelimitless-backend.spec").read_text(encoding="utf-8")
    assert source.count("local include_frontend=1") == 2
    assert "Build frontend assets for both LOCAL and CLOUD executables" in source
    assert 'INCLUDE_FRONTEND", "1"' in spec
    assert 'SELECTED_HOSTS[@]' in source
    assert 'if [[ "$BUILD_LOCAL" == "1" || "$BUILD_CLOUD" == "1"' in root_build


def test_vercel_frontend_shell_routes_all_features_to_the_vm():
    api = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
    config = (ROOT / "frontend" / "public" / "config.js").read_text(encoding="utf-8")
    vercel = (ROOT / "frontend" / "vercel.json").read_text(encoding="utf-8")
    assert "https://129-203-43-21.sslip.io:8000" in api
    assert "https://129-203-43-21.sslip.io:8000" in config
    assert "isVercelHost" in api and "isVercelHost" in config
    assert "import.meta.env.VITE_API_URL" in api
    assert "new URL(path, API_URL)" in api
    assert "cdn.storelimitless.workers.dev" not in api
    assert "cdn.storelimitless.workers.dev" not in vercel
    assert "https://129-203-43-21.sslip.io:8000/public/stream/:slug?external=1" in vercel
    assert "window.location.origin" in api
    assert 'const PUBLIC_APP_ORIGIN = "https://storelimitless.vercel.app";' in api
    assert "new URL(path, PUBLIC_APP_ORIGIN).toString()" in api
    assert "usesWorkerGateway" not in api
    assert "trycloudflare.com" not in api
    assert "TUNNEL_DISCOVERY_URL" not in api
    assert "shouldStartTunnelDiscovery" not in api
    assert "fetch(" not in api


def test_vm_cors_allows_the_installed_vercel_frontend_origin():
    app = (ROOT / "backend" / "server" / "app.py").read_text(encoding="utf-8")
    assert "from fastapi.middleware.cors import CORSMiddleware" in app
    assert 'allow_origins=["https://storelimitless.vercel.app"]' in app
    assert "allow_credentials=True" in app
    assert '"Content-Range"' in app
    assert '"Content-Disposition"' in app


def test_vm_setup_serves_direct_https_without_worker_origin_authentication():
    setup = (ROOT / "scripts" / "internal" / "setup-vm-origin.sh").read_text(encoding="utf-8")
    assert "reverse_proxy 127.0.0.1:8001" in setup
    assert "X-StoreLimitless-Origin-Key" not in setup
    assert "ORIGIN_AUTH_TOKEN" not in setup
    assert "build.sh proxy" not in setup
    assert "ufw allow 8000/tcp" in setup
    assert "ufw --force delete allow 5173/tcp" in setup


def test_android_cloud_discovery_retries_transient_health_failures_and_supports_older_fastapi():
    source = (
        ROOT / "android" / "app" / "src" / "main" / "java"
        / "com" / "storelimitless" / "mobile" / "BackendSelection.kt"
    ).read_text(encoding="utf-8")
    assert "readJson(HEALTH, 8_000)" in source
    assert "for (attempt in 0 until 3)" in source
    assert "status !in setOf(408, 425, 429, 500, 502, 503, 504)" in source
    assert 'readJson("$HOSTED_FRONTEND/openapi.json", 8_000)' in source
    assert 'paths.has("/auth/login") && paths.has("/auth/tree")' in source
    # A genuine 503 readiness failure must not be bypassed through OpenAPI.
    assert "if (status == 404)" in source
    assert "Direct VM backend unavailable: $lastFailure" in source


def test_android_uses_the_direct_vm_as_its_hosted_backend_and_webview_origin():
    source = (
        ROOT / "android" / "app" / "src" / "main" / "java"
        / "com" / "storelimitless" / "mobile" / "BackendSelection.kt"
    ).read_text(encoding="utf-8")
    assert 'private const val HOSTED_FRONTEND = "https://129-203-43-21.sslip.io:8000"' in source
    assert 'private const val HEALTH = "$HOSTED_FRONTEND/health"' in source
    assert "validatedHostedOrigin" in source
    assert "REGISTRY" not in source
    assert "cdn.storelimitless.workers.dev" not in source
    assert "storelimitless.vercel.app" not in source
    assert "trycloudflare.com" not in source
    api_passthrough = 'first in setOf("auth", "public", "health", "openapi.json", "docs", "redoc")'
    assert api_passthrough in source
    assert source.index(api_passthrough) < source.index('if (request.method != "GET") return denied()')
    main_activity = (
        ROOT / "android" / "app" / "src" / "main" / "java"
        / "com" / "storelimitless" / "mobile" / "MainActivity.kt"
    ).read_text(encoding="utf-8")
    manifest = (ROOT / "android" / "app" / "src" / "main" / "AndroidManifest.xml").read_text(encoding="utf-8")
    assert 'websiteHost = host == "storelimitless.vercel.app"' in main_activity
    assert '"storelimitless.vercel.app"' in main_activity
    assert 'android:host="129-203-43-21.sslip.io" android:port="8000"' in manifest
    assert 'android:host="storelimitless.vercel.app"' in manifest
    assert 'android:autoVerify="true"' not in manifest
    assert "return null" in source


def test_android_keeps_selectable_local_and_cloud_api_modes_on_one_vm_database():
    activity = (
        ROOT / "android" / "app" / "src" / "main" / "java"
        / "com" / "storelimitless" / "mobile" / "MainActivity.kt"
    ).read_text(encoding="utf-8")
    backend = (
        ROOT / "android" / "app" / "src" / "main" / "java"
        / "com" / "storelimitless" / "mobile" / "BackendSelection.kt"
    ).read_text(encoding="utf-8")
    runtime = (
        ROOT / "android" / "app" / "src" / "main" / "java"
        / "com" / "storelimitless" / "mobile" / "EmbeddedPythonRuntime.kt"
    ).read_text(encoding="utf-8")
    gradle = (ROOT / "android" / "app" / "build.gradle.kts").read_text(encoding="utf-8")
    foreground = (
        ROOT / "android" / "app" / "src" / "main" / "java"
        / "com" / "storelimitless" / "mobile" / "MobileTransferForegroundService.kt"
    ).read_text(encoding="utf-8")
    job = (
        ROOT / "android" / "app" / "src" / "main" / "java"
        / "com" / "storelimitless" / "mobile" / "MobileTransferJobService.kt"
    ).read_text(encoding="utf-8")

    startup = activity[
        activity.index("private fun startPreferredBackend()"):
        activity.index("private fun configureSystemBars()")
    ]
    assert "BackendSelection.discoverHosted()" in startup
    assert "BackendSelection.select(this, selected)" in startup
    assert "showStartupFailure" in startup and "VM backend is unavailable" in startup
    assert "EmbeddedPythonRuntime.start(this)" in startup
    assert "BackendSelection.LOCAL_API" in activity
    assert "val isRemote: Boolean get() = apiBase != LOCAL_API" in backend
    assert '.getBoolean(REMOTE, false)' in backend
    assert '.putBoolean(REMOTE, isRemote)' in backend
    assert "Embedded localhost server start requested" in runtime
    assert 'include("core/**/*.py")' in gradle
    assert "EmbeddedPythonRuntime.start" in foreground
    assert "EmbeddedPythonRuntime.start" in job
    assert "requestBackendSwitch" in activity
    assert "127.0.0.1:5432" not in activity



def test_cloudflare_worker_deploy_reads_api_key_from_local_env_without_export():
    source = (ROOT / "scripts" / "internal" / "deploy-cloudflare.py").read_text(encoding="utf-8")
    assert '"CLOUDFLARE_API_KEY"' in source
    assert 'ENV_FILE = ROOT / "core" / "utils" / "env.py"' in source
    assert "read_local_settings()" in source
    assert "CLOUDFLARE_API_TOKEN" not in source
    assert 'headers["X-Auth-Key"] = CLOUDFLARE_API_KEY' in source
    assert 'headers["Authorization"] = "Bearer " + CLOUDFLARE_API_KEY' in source
