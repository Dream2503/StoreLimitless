"""Focused Cloudflare VM deploy and proxy regressions; no external services required."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "scripts" / "internal" / "deploy-cloudflare.py"
WORKER = ROOT / "backend" / "cloudflare" / "worker.mjs"


class CloudflareVMDeployTests(unittest.TestCase):
    def run_script(self, **extra: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        for key in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_BACKEND_MODE", "VM_BACKEND_ORIGIN"):
            env.pop(key, None)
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

    def test_vm_mode_requires_origin_before_network_access(self) -> None:
        result = self.run_script(
            CLOUDFLARE_BACKEND_MODE="vm",
            CLOUDFLARE_API_TOKEN="not-a-real-token",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("VM_BACKEND_ORIGIN", result.stderr)

    def test_vm_mode_rejects_http_origin_before_network_access(self) -> None:
        result = self.run_script(
            CLOUDFLARE_BACKEND_MODE="vm",
            VM_BACKEND_ORIGIN="http://vm.example.com",
            CLOUDFLARE_API_TOKEN="not-a-real-token",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("public HTTPS origin", result.stderr)

    def test_vm_mode_rejects_worker_self_reference_before_network_access(self) -> None:
        result = self.run_script(
            CLOUDFLARE_BACKEND_MODE="vm",
            VM_BACKEND_ORIGIN="https://cdn.storelimitless.workers.dev",
            CLOUDFLARE_API_TOKEN="not-a-real-token",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must not point back", result.stderr)

    def test_vm_mode_rejects_credentials_and_paths(self) -> None:
        for origin in ("https://user:pass@vm.example.com", "https://vm.example.com/api"):
            with self.subTest(origin=origin):
                result = self.run_script(
                    CLOUDFLARE_BACKEND_MODE="vm",
                    VM_BACKEND_ORIGIN=origin,
                    CLOUDFLARE_API_TOKEN="not-a-real-token",
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("public HTTPS origin", result.stderr)

    def test_default_deployment_mode_remains_cloud(self) -> None:
        self.assertIn(
            'os.getenv("CLOUDFLARE_BACKEND_MODE", "cloud")',
            DEPLOY.read_text(encoding="utf-8"),
        )

    def test_worker_preflight_is_local_and_credentialed(self) -> None:
        source = WORKER.read_text(encoding="utf-8")
        self.assertIn('if (request.method === "OPTIONS") return preflight(request);', source)
        self.assertIn('"Access-Control-Allow-Credentials", "true"', source)
        self.assertIn('"Access-Control-Allow-Headers"', source)
        self.assertIn('"Access-Control-Max-Age"', source)
        self.assertIn("X-StoreLimitless-Player", source)
        self.assertIn("X-StoreLimitless-Playback-Id", source)
        self.assertIn("If-None-Match", source)
        self.assertIn("X-StoreLimitless-Audio-Cache-Ready", source)
        self.assertIn('origin === "null"', source)

    def test_worker_vm_proxy_preserves_range_and_streaming_body(self) -> None:
        source = WORKER.read_text(encoding="utf-8")
        self.assertIn("const headers = new Headers(request.headers);", source)
        self.assertNotIn('headers.delete("range")', source.lower())
        self.assertIn("new Request(target.href, request)", source)
        self.assertIn("new Request(upstreamRequest", source)
        self.assertIn("new Response(response.body", source)
        self.assertIn('url.pathname === "/worker-health"', source)
        self.assertIn('url.pathname === "/health" && backendMode !== "vm"', source)
        self.assertIn('responseHeaders.append("Vary", "Origin")', source)

    def test_static_vercel_frontend_compiles_vm_mode(self) -> None:
        api = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
        deploy = (ROOT / "scripts" / "internal" / "build-vercel.sh").read_text(encoding="utf-8")
        self.assertIn("import.meta.env.VITE_HOST_MODE", api)
        self.assertIn("runtimeConfig.HOST_MODE || buildHostMode", api)
        self.assertIn('VITE_HOST_MODE="$FRONTEND_HOST_MODE"', deploy)
        self.assertIn('FRONTEND_HOST_MODE="${VERCEL_FRONTEND_HOST_MODE:-VM}"', deploy)
        self.assertIn("const usesDynamicTunnel = !IS_VM_HOST", api)

    def test_worker_runtime_harness_covers_vm_proxy_contract(self) -> None:
        harness = ROOT / "tests" / "cloudflare_vm_worker.test.mjs"
        self.assertTrue(harness.is_file())
        content = harness.read_text(encoding="utf-8")
        for expected in ("Range", "If-Range", "PUT", "worker-health", "Vary"):
            self.assertIn(expected, content)

    def test_worker_runtime_harness_covers_vm_proxy_contract(self) -> None:
        harness = ROOT / "tests" / "cloudflare_vm_worker.test.mjs"
        self.assertTrue(harness.is_file())
        content = harness.read_text(encoding="utf-8")
        for expected in ("Range", "If-Range", "PUT", "worker-health", "Vary"):
            self.assertIn(expected, content)


    def test_vm_deployment_uses_registry_without_fixed_origin(self) -> None:
        source = DEPLOY.read_text(encoding="utf-8")
        self.assertIn('os.getenv("CLOUDFLARE_BACKEND_MODE", "cloud")', source)
        self.assertIn('{"type":"plain_text","name":"BACKEND_MODE","text":BACKEND_MODE}', source)
        self.assertNotIn('name":"VM_BACKEND_ORIGIN"', source)

    def test_vm_runtime_uses_named_tunnel_and_loopback_only(self) -> None:
        config = (ROOT / "core" / "config.py").read_text(encoding="utf-8")
        main = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
        binaries = (ROOT / "core" / "runtime" / "binaries.py").read_text(encoding="utf-8")
        self.assertIn("VM_TUNNEL_HOSTNAME", config)
        self.assertIn("VM_TUNNEL_TOKEN", config)
        self.assertIn("start_named_cloudflare_tunnel", main)
        self.assertIn('host="127.0.0.1" if HOST == "VM" else "0.0.0.0"', main)
        self.assertIn('"http://127.0.0.1:8000"', binaries)
        self.assertIn('"--token"', binaries)
        self.assertIn('"--token-file"', binaries)

    def test_vm_does_not_launch_frontend(self) -> None:
        main = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
        self.assertIn('if not frozen and HOST == "LOCAL":', main)
        self.assertIn('if HOST == "LOCAL":\n            if frozen:', main)

    def test_worker_rejects_unknown_backend_mode(self) -> None:
        source = WORKER.read_text(encoding="utf-8")
        self.assertIn('backendMode !== "cloud" && backendMode !== "vm"', source)


if __name__ == "__main__":
    unittest.main()
