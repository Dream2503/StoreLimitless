"""Focused Cloudflare Quick Tunnel deployment regressions; no external services required."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "scripts" / "internal" / "deploy-cloudflare.py"
WORKER = ROOT / "backend" / "cloudflare" / "worker.mjs"
WEBDAV_WORKER = ROOT / "backend" / "cloudflare" / "webdav-worker.mjs"


class CloudflareQuickTunnelDeployTests(unittest.TestCase):
    def run_script(self, **extra: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(extra)
        return subprocess.run(
            [sys.executable, str(DEPLOY)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_missing_credentials_fails_before_network_access(self) -> None:
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CLOUDFLARE_API_TOKEN", result.stderr)

    def test_deploy_helper_uses_registry_without_fixed_origin(self) -> None:
        source = DEPLOY.read_text(encoding="utf-8")
        self.assertIn("TUNNEL_REGISTRATION_KEY", source)
        self.assertIn("REGISTRY", source)
        self.assertNotIn("BACKEND_MODE", source)
        self.assertNotIn("VM_BACKEND_ORIGIN", source)

    def test_deploy_helper_includes_both_worker_entrypoints(self) -> None:
        source = DEPLOY.read_text(encoding="utf-8")
        self.assertIn('"cdn":', source)
        self.assertIn('"webdav":', source)
        self.assertIn('for role, source in SOURCES.items()', source)

    def test_webdav_worker_uses_the_shared_quick_tunnel_registry(self) -> None:
        source = WEBDAV_WORKER.read_text(encoding="utf-8")
        self.assertIn('REGISTRY_KEY = "current-tunnel"', source)
        self.assertIn("quickTunnelOrigin", source)
        self.assertIn('"/webdav" + url.pathname', source)
        self.assertIn('headers.get("Destination")', source)
        self.assertIn("new Response(upstreamResponse.body", source)
        self.assertIn("cache: \"no-store\"", source)
        self.assertNotIn("129.203.8.72", source)

    def test_worker_runtime_harness_covers_quick_tunnel(self) -> None:
        harness = ROOT / "tests" / "cloudflare_worker.test.mjs"
        content = harness.read_text(encoding="utf-8")
        worker = WORKER.read_text(encoding="utf-8")
        for expected in ("trycloudflare.com", "api/register", "Range"):
            self.assertIn(expected, content)
        self.assertIn("no-store", worker)

    def test_supported_host_modes_are_local_and_cloud(self) -> None:
        config = (ROOT / "core" / "config.py").read_text(encoding="utf-8")
        main = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
        packaged_frontend = (ROOT / "backend" / "server" / "frontend.py").read_text(encoding="utf-8")
        self.assertNotIn('if value == "VM":', config)
        self.assertNotIn('value = "CLOUD"', config)
        self.assertIn('Unsupported HOST=', config)
        self.assertNotIn('HOST == "VM"', main)
        self.assertNotIn("VM_BACKEND_URL", packaged_frontend)
        self.assertNotIn('HOST == "VM"', packaged_frontend)
        self.assertIn('HOST == "CLOUD"', main)
        self.assertIn("start_cloudflare_tunnel", main)


    def test_tunnel_registration_logs_and_verifies_the_live_registry(self) -> None:
        runtime = (ROOT / "core" / "runtime" / "__init__.py").read_text(encoding="utf-8")
        main = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
        self.assertIn("New Cloudflare Quick Tunnel generated:", runtime)
        self.assertIn("response={_safe_registration_body(body)}", runtime)
        self.assertIn("/api/current-upstream", runtime)
        self.assertIn("actual_url == expected_url", runtime)
        self.assertIn("for check in range(1, 16)", runtime)
        self.assertIn("after 75 seconds", runtime)
        self.assertIn("Worker accepted the derived registration credential", runtime)
        self.assertIn("after 3 attempts", main)
        self.assertIn("Startup has been aborted", main)
        self.assertNotIn("while not await to_thread(register_cloudflare_backend_tunnel", main)

    def test_legacy_vm_selector_is_rejected(self) -> None:
        env = os.environ.copy()
        env["HOST"] = "VM"
        result = subprocess.run(
            [sys.executable, "-c", "from core.config import HOST"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unsupported HOST='VM'", result.stderr)

    def test_hosted_frontend_keeps_dynamic_tunnel_discovery(self) -> None:
        api = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
        self.assertIn("usesDynamicTunnel", api)
        self.assertIn("/api/current-upstream", api)



if __name__ == "__main__":
    unittest.main()
