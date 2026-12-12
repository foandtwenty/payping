#!/usr/bin/env bash
set -euo pipefail

STAGE_DIR="/tmp/payping-deploy"
APP_DIR="/opt/payping"
ETC_DIR="/etc/payping"
STATE_DIR="/var/lib/payping"
SERVICE_FILE="/etc/systemd/system/payping.service"
TOOLS_DIR="/opt/payping-deploy"
UV="$TOOLS_DIR/tools/bin/uv"

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo bash $0" >&2
  exit 1
fi

if ! id -u payping >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin payping
fi

systemctl stop payping >/dev/null 2>&1 || true

mkdir -p "$APP_DIR" "$ETC_DIR" "$STATE_DIR"
rm -rf "$APP_DIR/src" "$APP_DIR/pyproject.toml" "$APP_DIR/uv.lock" "$APP_DIR/README.md"
cp -r "$STAGE_DIR/src" "$APP_DIR/src"
cp "$STAGE_DIR/pyproject.toml" "$STAGE_DIR/uv.lock" "$STAGE_DIR/README.md" "$APP_DIR/"

if ! python3 -m ensurepip --version >/dev/null 2>&1; then
  DEBIAN_FRONTEND=noninteractive apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv
fi

# Install exactly the versions pinned in uv.lock, the same way autodeploy does.
if [[ ! -x "$UV" ]]; then
  python3 -m venv "$TOOLS_DIR/tools"
  "$TOOLS_DIR/tools/bin/pip" install --disable-pip-version-check --no-cache-dir uv==0.13.9
fi
UV_PROJECT_ENVIRONMENT="$APP_DIR/.venv" UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1 \
  "$UV" --directory "$APP_DIR" sync --locked --no-dev --no-editable --python "$(command -v python3)"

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
