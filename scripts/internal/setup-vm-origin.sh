#!/usr/bin/env bash
#
# Configure Caddy as the public HTTPS/HTTP edge for the fixed VM origin.
# Public endpoint:
#   https://<ip-dashes>.sslip.io:8000 -> FastAPI on 127.0.0.1:8001
#
# The React frontend remains deployed independently on Vercel; this VM does
# not build, host, or expose frontend assets.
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
[[ "$(id -u)" -eq 0 ]] || die "Run with sudo: sudo bash scripts/internal/setup-vm-origin.sh"

# Reject an old CLOUD process that still owns the public API port 8000.
# Caddy's own listener is safe on reruns; any other process must be stopped first.
if command -v ss >/dev/null 2>&1; then
    for port in 8000; do
        listeners="$(ss -H -ltnp "sport = :$port" 2>/dev/null || true)"
        conflicts="$(printf '%s\n' "$listeners" | grep -v 'users:(("caddy"' || true)"
        if [[ -n "$conflicts" ]]; then
            die "Port $port is occupied by a non-Caddy process. Stop the old StoreLimitless CLOUD server before installing or reconfiguring the VM reverse proxy."
        fi
    done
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
    # Retire the previous VM-hosted frontend listener.
    ufw --force delete allow 5173/tcp >/dev/null 2>&1 || true
fi

log "VM origin proxy configured"
printf 'Public FastAPI: https://%s:8000 (Caddy TLS -> 127.0.0.1:8001)\n' "$ORIGIN_HOST"
printf 'Frontend: https://storelimitless.vercel.app (hosted independently on Vercel)\n'
printf 'Certificate issuance requires inbound TCP ports 80 and 443.\n'
printf 'Also allow inbound TCP port 8000 in your VM provider firewall.\n'
printf 'The origin token is installed privately at /etc/storelimitless/origin.env.\n'
printf 'Now run ./build.sh proxy to deploy the Worker with the matching origin token.\n'
