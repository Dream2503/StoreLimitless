#!/usr/bin/env bash
#
# Configure Caddy as the public HTTPS/HTTP edge for the fixed VM origin.
# Public endpoints:
#   https://<ip-dashes>.sslip.io:8000 -> FastAPI on 127.0.0.1:8001
#   https://<ip-dashes>.sslip.io:5173 -> React frontend on 127.0.0.1:5174
#
# Run on the VM from the StoreLimitless repository root. The same derived
# origin token is installed for Caddy and injected into the CDN Worker when
# ./build.sh proxy is deployed. SECRET_KEY is parsed as a literal; env.py
# is never executed by this script.

set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "$BASH_SOURCE")/../.." && pwd)"
ENV_FILE="$ROOT/core/utils/env.py"
VM_PUBLIC_IP="${STORELIMITLESS_VM_PUBLIC_IP:-129.203.43.21}"

log() { printf '\n\033[1;32m==>\033[0m %s\n' "$*"; }
die() { printf '\n\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[[ "$(uname -s)" == "Linux" ]] || die "This setup script supports Linux VMs."
[[ -f "$ENV_FILE" ]] || die "Missing $ENV_FILE. Run this from the StoreLimitless repository with its local env.py."
[[ "$(id -u)" -eq 0 ]] || die "Run with sudo: sudo ./scripts/internal/setup-vm-origin.sh"

# First installation must not collide with the old CLOUD process that used
# public :8000/:5173 directly. A running Caddy service is safe to reconfigure.
if ! systemctl is-active --quiet caddy; then
    python3 - <<'PY'
import socket
for port in (8000, 5173):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("0.0.0.0", port))
    except OSError as error:
        raise SystemExit(
            f"Port {port} is already in use ({error}). Stop the old StoreLimitless "
            "CLOUD server before installing the VM reverse proxy."
        )
    finally:
        listener.close()
PY
fi

python3 - "$VM_PUBLIC_IP" "$ENV_FILE" <<'PY'
import ast
import ipaddress
import sys
ip = ipaddress.ip_address(sys.argv[1])
if not isinstance(ip, ipaddress.IPv4Address) or not ip.is_global:
    raise SystemExit("STORELIMITLESS_VM_PUBLIC_IP must be a globally routable IPv4 address.")
tree = ast.parse(open(sys.argv[2], encoding="utf-8").read())
for node in tree.body:
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "SECRET_KEY":
        value_node = node.value
    elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "SECRET_KEY" for t in node.targets):
        value_node = node.value
    else:
        continue
    value = ast.literal_eval(value_node) if value_node is not None else None
    if isinstance(value, str) and len(value) >= 32:
        raise SystemExit(0)
    break
raise SystemExit("core/utils/env.py must contain a literal SECRET_KEY string of at least 32 characters.")
PY

ORIGIN_HOST="$(printf '%s' "$VM_PUBLIC_IP" | tr '.' '-').sslip.io"
ORIGIN_TOKEN="$(python3 - "$ENV_FILE" <<'PY'
import ast
import hashlib
import hmac
import sys
tree = ast.parse(open(sys.argv[1], encoding="utf-8").read())
secret = None
for node in tree.body:
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "SECRET_KEY":
        value_node = node.value
    elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "SECRET_KEY" for t in node.targets):
        value_node = node.value
    else:
        continue
    secret = ast.literal_eval(value_node) if value_node is not None else None
    break
if not isinstance(secret, str) or len(secret) < 32:
    raise SystemExit("A literal SECRET_KEY of at least 32 characters is required.")
print(hmac.new(secret.encode(), b"storelimitless-vm-origin-v1", hashlib.sha256).hexdigest())
PY
)"

if ! command -v caddy >/dev/null 2>&1; then
    log "Installing Caddy"
    apt-get update
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
    install -d -m 0755 /usr/share/keyrings
    curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
      | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
      -o /etc/apt/sources.list.d/caddy-stable.list
    apt-get update
    apt-get install -y caddy
fi

install -d -m 0750 /etc/storelimitless
printf 'STORELIMITLESS_ORIGIN_TOKEN=%s\n' "$ORIGIN_TOKEN" > /etc/storelimitless/origin.env
chmod 0600 /etc/storelimitless/origin.env

install -d -m 0755 /etc/systemd/system/caddy.service.d
cat > /etc/systemd/system/caddy.service.d/storelimitless-origin.conf <<'EOF'
[Service]
EnvironmentFile=/etc/storelimitless/origin.env
EOF

# Keep existing Caddy sites intact. StoreLimitless owns a separate imported
# site file so rerunning this setup does not overwrite unrelated VM services.
install -d -m 0755 /etc/caddy/storelimitless.d
cat > /etc/caddy/storelimitless.d/storelimitless.caddy <<EOF
https://$ORIGIN_HOST:8000 {
    @unauthorized {
        not header X-StoreLimitless-Origin-Key {\$STORELIMITLESS_ORIGIN_TOKEN}
    }
    respond @unauthorized 404
    reverse_proxy 127.0.0.1:8001
}

https://$ORIGIN_HOST:5173 {
    reverse_proxy 127.0.0.1:5174
}
EOF

touch /etc/caddy/Caddyfile
if ! grep -Fq 'import /etc/caddy/storelimitless.d/*.caddy' /etc/caddy/Caddyfile; then
    printf '\nimport /etc/caddy/storelimitless.d/*.caddy\n' >> /etc/caddy/Caddyfile
fi

# caddy validate reads environment placeholders from this shell; the running
# service receives the same value from its private systemd EnvironmentFile.
export STORELIMITLESS_ORIGIN_TOKEN="$ORIGIN_TOKEN"
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl daemon-reload
systemctl enable caddy
systemctl restart caddy

if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    ufw allow 80/tcp
    ufw allow 443/tcp
    ufw allow 8000/tcp
    ufw allow 5173/tcp
fi

log "VM origin proxy configured"
printf 'Public FastAPI: https://%s:8000 (Caddy TLS -> 127.0.0.1:8001)\n' "$ORIGIN_HOST"
printf 'Public frontend: https://%s:5173 (Caddy TLS -> 127.0.0.1:5174)\n' "$ORIGIN_HOST"
printf 'Certificate issuance requires inbound TCP ports 80 and 443.\n'
printf 'Also allow inbound TCP ports 8000 and 5173 in your VM provider firewall.\n'
printf 'The origin token is installed privately at /etc/storelimitless/origin.env.\n'
printf 'Now run ./build.sh proxy to deploy the Worker with the matching origin token.\n'
