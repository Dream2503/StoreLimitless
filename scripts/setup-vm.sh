#!/usr/bin/env bash
set -euo pipefail
umask 077
APP_DIR="${APP_DIR:-/home/ubuntu/StoreLimitless}"
SERVICE_USER="${SERVICE_USER:-ubuntu}"
ENV_DIR="/etc/storelimitless"
ENV_FILE="${ENV_DIR}/storelimitless.env"
sudo install -d -m 0750 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${ENV_DIR}"
if sudo test -e "${ENV_FILE}"; then
  echo "Keeping existing ${ENV_FILE}; review it before enabling the service."
else
  SECRET="$(openssl rand -hex 32)"
  printf 'STORELIMITLESS_ORIGIN_SECRET=%s\n' "${SECRET}" | sudo tee "${ENV_FILE}" >/dev/null
  sudo chmod 0600 "${ENV_FILE}"
  echo "Generated ${ENV_FILE}. Copy its value to CLOUDFLARE_ORIGIN_SECRET before deploying Workers."
fi
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y nginx certbot python3-venv ufw openssl
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw --force enable
sudo install -d -m 0755 /var/www/certbot
sudo install -m 0644 infra/nginx/storelimitless.conf.template /etc/nginx/sites-available/storelimitless
sudo ln -sfn /etc/nginx/sites-available/storelimitless /etc/nginx/sites-enabled/storelimitless
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl reload nginx || sudo systemctl enable --now nginx
echo "Run certbot for the exact public IP/name, then install infra/systemd/storelimitless.service."
