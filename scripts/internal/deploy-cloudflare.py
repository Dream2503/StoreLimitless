"""Deploy direct-IP Workers without reading application credentials."""
import json
import os
import secrets
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT = os.getenv("CLOUDFLARE_ACCOUNT_ID", "2df465f0d79bee90d527cb3c0aeeb30a")
API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")
ORIGIN_SECRET = os.getenv("CLOUDFLARE_ORIGIN_SECRET", "").strip()
if not API_TOKEN:
    raise SystemExit("CLOUDFLARE_API_TOKEN is required.")
BASE = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}"
SOURCE = (ROOT / "backend" / "cloudflare" / "worker.mjs").read_bytes()


def api(method, path, body=None, content_type="application/json"):
    request = urllib.request.Request(
        BASE + path,
        method=method,
        data=body,
        headers={"Authorization": "Bearer " + API_TOKEN, "Content-Type": content_type},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as result:
            payload = json.load(result)
    except urllib.error.HTTPError as error:
        raise SystemExit(f"Cloudflare {method} {path}: HTTP {error.code}") from None
    if not payload.get("success"):
        raise SystemExit(f"Cloudflare {method} {path} did not succeed")
    return payload.get("result")


for role in ("cdn", "webdav"):
    bindings = [{"type": "plain_text", "name": "ROLE", "text": role}]
    if ORIGIN_SECRET:
        bindings.append({"type": "secret_text", "name": "ORIGIN_SECRET", "text": ORIGIN_SECRET})
    metadata = {"main_module": "worker.mjs", "compatibility_date": "2026-11-29", "bindings": bindings}
    boundary = secrets.token_hex(24)
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n'
        "Content-Type: application/json\r\n\r\n"
    ).encode() + json.dumps(metadata).encode() + (
        f'\r\n--{boundary}\r\nContent-Disposition: form-data; '
        'name="worker.mjs"; filename="worker.mjs"\r\n'
        "Content-Type: application/javascript+module\r\n\r\n"
    ).encode() + SOURCE + f"\r\n--{boundary}--\r\n".encode()
    api("PUT", f"/workers/scripts/{role}", body, f"multipart/form-data; boundary={boundary}")
    api(
        "POST",
        f"/workers/scripts/{role}/subdomain",
        json.dumps({"enabled": True, "previews_enabled": False}).encode(),
    )
    print(f"Deployed https://{role}.storelimitless.workers.dev (direct HTTPS VM origin)")
