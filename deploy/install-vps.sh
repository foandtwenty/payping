#!/usr/bin/env bash
set -euo pipefail

STAGE_DIR="/tmp/payping-deploy"
APP_DIR="/opt/payping"
ETC_DIR="/etc/payping"
STATE_DIR="/var/lib/payping"
SERVICE_FILE="/etc/systemd/system/payping.service"

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo bash $0" >&2
  exit 1
fi

if ! id -u payping >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin payping
fi

systemctl stop payping >/dev/null 2>&1 || true

mkdir -p "$APP_DIR" "$ETC_DIR" "$STATE_DIR"
rm -rf "$APP_DIR/src" "$APP_DIR/pyproject.toml" "$APP_DIR/README.md"
cp -r "$STAGE_DIR/src" "$APP_DIR/src"
cp "$STAGE_DIR/pyproject.toml" "$APP_DIR/pyproject.toml"
cp "$STAGE_DIR/README.md" "$APP_DIR/README.md"

if ! python3 -m ensurepip --version >/dev/null 2>&1; then
  DEBIAN_FRONTEND=noninteractive apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv
fi

if [[ ! -x "$APP_DIR/.venv/bin/pip" ]]; then
  rm -rf "$APP_DIR/.venv"
  python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install --upgrade --no-cache-dir "$APP_DIR"

if [[ -f "$STAGE_DIR/payping.env" ]]; then
  sed -E '/^DB_PATH=/d' "$STAGE_DIR/payping.env" > "$STAGE_DIR/payping.env.clean"
  echo "DB_PATH=$STATE_DIR/payping.db" >> "$STAGE_DIR/payping.env.clean"
  install -m 0640 -o root -g payping "$STAGE_DIR/payping.env.clean" "$ETC_DIR/payping.env"
fi

if [[ -f "$STAGE_DIR/payping.db" ]] && [[ ! -f "$STATE_DIR/payping.db" ]]; then
  install -m 0600 -o payping -g payping "$STAGE_DIR/payping.db" "$STATE_DIR/payping.db"
fi

chown -R root:root "$APP_DIR"
chown -R payping:payping "$STATE_DIR"
chmod 0750 "$ETC_DIR" "$STATE_DIR"

install -m 0644 -o root -g root "$STAGE_DIR/payping.service" "$SERVICE_FILE"

systemctl daemon-reload
systemctl enable --now payping
systemctl --no-pager --full status payping || true

rm -rf "$STAGE_DIR"
echo "PayPing deployed successfully."
