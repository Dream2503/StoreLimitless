from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class VMOriginAuthContractTests(unittest.TestCase):
    def test_auth_gate_is_optional_until_secret_is_provisioned(self) -> None:
        source = (ROOT / "backend" / "server" / "app.py").read_text(encoding="utf-8")
        self.assertIn("and bool(ORIGIN_AUTH_SECRET)", source)
        self.assertIn("X-StoreLimitless-Origin-Secret", source)
        self.assertIn('path.startswith(("/api", "/auth", "/webdav"))', source)

    def test_vm_runtime_does_not_start_cloudflared(self) -> None:
        source = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("start_named_cloudflare_tunnel", source)
        self.assertNotIn("register_cloudflare_backend_tunnel", source)
        self.assertIn('host="127.0.0.1" if HOST == "VM" else "0.0.0.0"', source)


if __name__ == "__main__":
    unittest.main()
