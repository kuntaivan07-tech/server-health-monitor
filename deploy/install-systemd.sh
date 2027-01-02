#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/server-health-monitor"
SERVICE_USER="monitor"

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root (e.g. sudo bash deploy/install-systemd.sh)"
  exit 1
fi

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

mkdir -p "$APP_DIR/data"
cp -r . "$APP_DIR/"

if [[ ! -f "$APP_DIR/config.yaml" ]]; then
  cp "$APP_DIR/config.example.yaml" "$APP_DIR/config.yaml"
fi
if [[ ! -f "$APP_DIR/.env" ]]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  chmod 600 "$APP_DIR/.env"
fi

python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"

cp "$APP_DIR/deploy/server-health-monitor.service" /etc/systemd/system/server-health-monitor.service
systemctl daemon-reload
systemctl enable server-health-monitor.service

echo ""
echo "Installed to $APP_DIR."
echo "Next steps:"
echo "  1. Edit $APP_DIR/.env (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)"
echo "  2. Edit $APP_DIR/config.yaml (thresholds, services, ports, HTTP checks)"
echo "  3. Validate: $APP_DIR/.venv/bin/python $APP_DIR/main.py --config $APP_DIR/config.yaml --check-config"
echo "  4. Start:    systemctl start server-health-monitor && journalctl -u server-health-monitor -f"
