#!/usr/bin/env bash
#
# Configure Caddy as the direct public HTTPS edge for the StoreLimitless VM.
# Public endpoint:
#   https://<ip-dashes>.sslip.io:8000 -> FastAPI (API + static React assets)
#                                      on 127.0.0.1:8001
#
# The single FastAPI process serves both API routes and packaged frontend files.
# Vercel and the Cloudflare Worker are not in the live request path.
#
# Run on the VM from the StoreLimitless repository root.

set -Eeuo pipefail

# Demote this script and all child processes on Linux. nice 19 is the
# lowest normal CPU priority; ionice idle class (3) is the lowest I/O class.
if [[ "$(uname -s)" == "Linux" ]]; then
    if command -v renice >/dev/null 2>&1; then
        renice -n 19 -p "$" >/dev/null 2>&1 || true
    fi
    if command -v ionice >/dev/null 2>&1; then
        ionice -c 3 -p "$" >/dev/null 2>&1 || true
    fi
fi

ROOT="$(cd -- "$(dirname -- "$BASH_SOURCE")/../.." && pwd)"
VM_PUBLIC_IP="${STORELIMITLESS_VM_PUBLIC_IP:-129.203.43.21}"

log() { printf '\n\033[1;32m==>\033[0m %s\n' "$*"; }
die() { printf '\n\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[[ "$(uname -s)" == "Linux" ]] || die "This setup script supports Linux VMs."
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

python3 - "$VM_PUBLIC_IP" <<'PY'
import ipaddress
import sys
ip = ipaddress.ip_address(sys.argv[1])
if not isinstance(ip, ipaddress.IPv4Address) or not ip.is_global:
    raise SystemExit("STORELIMITLESS_VM_PUBLIC_IP must be a globally routable IPv4 address.")
PY

ORIGIN_HOST="$(printf '%s' "$VM_PUBLIC_IP" | tr '.' '-').sslip.io"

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

# Retire the old Worker-to-VM origin secret. Direct clients use normal
# StoreLimitless account/session authentication; Caddy needs no shared key.
rm -f /etc/systemd/system/caddy.service.d/storelimitless-origin.conf
rmdir /etc/systemd/system/caddy.service.d 2>/dev/null || true
rm -f /etc/storelimitless/origin.env

# Keep existing Caddy sites intact. StoreLimitless owns a separate imported
# site file so rerunning this setup does not overwrite unrelated VM services.
install -d -m 0755 /etc/caddy/storelimitless.d
cat > /etc/caddy/storelimitless.d/storelimitless.caddy <<EOF
https://$ORIGIN_HOST:8000 {
    reverse_proxy 127.0.0.1:8001
}

EOF

touch /etc/caddy/Caddyfile
if ! grep -Fq 'import /etc/caddy/storelimitless.d/*.caddy' /etc/caddy/Caddyfile; then
    printf '\nimport /etc/caddy/storelimitless.d/*.caddy\n' >> /etc/caddy/Caddyfile
fi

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
printf 'Direct website + API: https://%s:8000 (Caddy TLS -> 127.0.0.1:8001)\n' "$ORIGIN_HOST"
printf 'The VM serves the UI, API, uploads and media directly; Vercel/Worker are not used.\n'
printf 'Certificate issuance requires inbound TCP ports 80 and 443.\n'
printf 'Also allow inbound TCP port 8000 in your VM provider firewall.\n'
printf 'Set STORELIMITLESS_VM_PUBLIC_IP=%s when launching if using a non-default IP.\n' "$VM_PUBLIC_IP"
