"""Deploy the CDN Worker as a fixed reverse proxy to the StoreLimitless VM."""
from __future__ import annotations

import ast
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import urllib.error
import urllib.request
from pathlib import Path

import os
import shutil
import subprocess
import sys


def _set_lowest_script_priority() -> None:
    """Run this maintenance script at the lowest normal Linux CPU/I/O priority."""
    if sys.platform != "linux":
        return
    try:
        os.setpriority(os.PRIO_PROCESS, 0, 19)
    except OSError:
        pass
    ionice = shutil.which("ionice")
    if ionice:
        subprocess.run(
            [ionice, "-c", "3", "-p", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


_set_lowest_script_priority()

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT = os.getenv("CLOUDFLARE_ACCOUNT_ID", "2df465f0d79bee90d527cb3c0aeeb30a")
VM_PUBLIC_IP = os.getenv("STORELIMITLESS_VM_PUBLIC_IP", "129.203.43.21").strip()
ENV_FILE = ROOT / "core" / "utils" / "env.py"
SOURCE = (ROOT / "backend" / "cloudflare" / "worker.mjs").read_bytes()
BASE = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}"


def read_local_settings() -> dict[str, str]:
    """Read literal credentials from env.py without executing the module."""
    if not ENV_FILE.is_file():
        raise SystemExit(f"Local environment file is missing: {ENV_FILE}")
    try:
        tree = ast.parse(ENV_FILE.read_text(encoding="utf-8"), filename=str(ENV_FILE))
    except (OSError, SyntaxError) as error:
        raise SystemExit(f"Could not parse {ENV_FILE}: {error}") from error

    settings: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name, value_node = node.target.id, node.value
        elif isinstance(node, ast.Assign):
            targets = [target for target in node.targets if isinstance(target, ast.Name)]
            if len(targets) != 1:
                continue
            name, value_node = targets[0].id, node.value
        else:
            continue

        if name not in {"SECRET_KEY", "CLOUDFLARE_API_KEY", "CLOUDFLARE_EMAIL"} or value_node is None:
            continue
        try:
            value = ast.literal_eval(value_node)
        except (ValueError, TypeError, SyntaxError):
            continue
        if isinstance(value, str):
            settings[name] = value

    secret_key = settings.get("SECRET_KEY", "")
    if len(secret_key) < 32:
        raise SystemExit("core/utils/env.py must contain a literal SECRET_KEY string of at least 32 characters.")
    if not settings.get("CLOUDFLARE_API_KEY", "").strip():
        raise SystemExit("core/utils/env.py must contain a non-empty CLOUDFLARE_API_KEY string.")
    return settings


LOCAL_SETTINGS = read_local_settings()
CLOUDFLARE_API_KEY = LOCAL_SETTINGS["CLOUDFLARE_API_KEY"].strip()
CLOUDFLARE_EMAIL = LOCAL_SETTINGS.get("CLOUDFLARE_EMAIL", "").strip()
secret_key = LOCAL_SETTINGS["SECRET_KEY"]
ORIGIN_AUTH_TOKEN = hmac.new(
    secret_key.encode("utf-8"),
    b"storelimitless-vm-origin-v1",
    hashlib.sha256,
).hexdigest()
del secret_key, LOCAL_SETTINGS

try:
    VM_PUBLIC_IP = str(ipaddress.IPv4Address(VM_PUBLIC_IP))
except ipaddress.AddressValueError:
    raise SystemExit("STORELIMITLESS_VM_PUBLIC_IP must be a valid public IPv4 address.") from None
if not ipaddress.IPv4Address(VM_PUBLIC_IP).is_global:
    raise SystemExit("STORELIMITLESS_VM_PUBLIC_IP must be a globally routable public IPv4 address.")

origin_host = VM_PUBLIC_IP.replace(".", "-") + ".sslip.io"
VM_API_ORIGIN = f"https://{origin_host}:8000"
def api(method: str, path: str, body=None, content_type: str = "application/json"):
    headers = {"Content-Type": content_type}
    if CLOUDFLARE_EMAIL:
        # Global API Key authentication requires both headers.
        headers["X-Auth-Email"] = CLOUDFLARE_EMAIL
        headers["X-Auth-Key"] = CLOUDFLARE_API_KEY
    else:
        # API Tokens use Bearer auth. This also supports a token stored under
        # the requested CLOUDFLARE_API_KEY setting name in the local env.py.
        headers["Authorization"] = "Bearer " + CLOUDFLARE_API_KEY

    request = urllib.request.Request(
        BASE + path,
        method=method,
        data=body,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as result:
            payload = json.load(result)
    except urllib.error.HTTPError as error:
        details = error.read(4096).decode("utf-8", errors="replace")
        raise SystemExit(f"Cloudflare {method} {path}: HTTP {error.code}: {details}") from None
    if not payload.get("success"):
        raise SystemExit(f"Cloudflare {method} {path} did not succeed: {payload.get('errors')}")
    return payload.get("result")


subdomain = api("GET", "/workers/subdomain").get("subdomain")
if subdomain != "storelimitless":
    raise SystemExit("Expected the account's Workers subdomain to be storelimitless.")

scripts = api("GET", "/workers/scripts")
existing = next((script for script in scripts if script.get("id") == "cdn"), {})
migration_tag = existing.get("migration_tag")

bindings = [
    {"type": "plain_text", "name": "VM_API_ORIGIN", "text": VM_API_ORIGIN},
    {"type": "secret_text", "name": "ORIGIN_AUTH_TOKEN", "text": ORIGIN_AUTH_TOKEN},
]
metadata = {
    "main_module": "worker.mjs",
    "compatibility_date": "2026-12-30",
    "compatibility_flags": [
        "allow_custom_ports",
        "global_fetch_strictly_public",
    ],
    "bindings": bindings,
}

if migration_tag == "tunnel-registry-v1":
    # This retires the old registry class and deletes its obsolete DO state.
    metadata["migrations"] = {
        "old_tag": migration_tag,
        "new_tag": "vm-origin-proxy-v1",
        "deleted_classes": ["TunnelRegistry"],
    }
elif migration_tag and migration_tag != "vm-origin-proxy-v1":
    raise SystemExit(
        f"Unexpected existing Durable Object migration tag {migration_tag!r}; "
        "inspect the deployed Worker before changing its migration history."
    )

boundary = secrets.token_hex(24)
body = (
    f"--{boundary}\r\nContent-Disposition: form-data; name=\"metadata\"\r\n"
    "Content-Type: application/json\r\n\r\n".encode()
    + json.dumps(metadata).encode()
    + f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"worker.mjs\"; "
      "filename=\"worker.mjs\"\r\nContent-Type: application/javascript+module\r\n\r\n".encode()
    + SOURCE
    + f"\r\n--{boundary}--\r\n".encode()
)
api("PUT", "/workers/scripts/cdn", body, f"multipart/form-data; boundary={boundary}")
api(
    "POST",
    "/workers/scripts/cdn/subdomain",
    json.dumps({"enabled": True, "previews_enabled": False}).encode(),
)
print("Deployed https://cdn.storelimitless.workers.dev")
print(f"VM FastAPI origin : {VM_API_ORIGIN}")
print("Vercel frontend   : https://storelimitless.vercel.app (not deployed by this script)")
print("Cloudflare credentials were read from core/utils/env.py and were not printed.")
print("The VM origin authorization token was derived from SECRET_KEY and was not printed.")
