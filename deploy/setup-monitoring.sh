#!/usr/bin/env bash
# Turn on Telegram alerts about PayPing failures. Safe to run again after updates.
#   sudo bash deploy/setup-monitoring.sh <your Telegram id>
# The id is a number; @userinfobot in Telegram shows it.
set -euo pipefail
umask 022

[[ $EUID -eq 0 ]] || { echo "Run as root" >&2; exit 1; }
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

env_file=/etc/payping/payping.env
[[ -f $env_file ]] || { echo "$env_file not found: install PayPing first" >&2; exit 1; }

owner=${1:-}
if [[ -n $owner ]]; then
    [[ $owner =~ ^-?[0-9]+$ ]] || { echo "Telegram id must be a number" >&2; exit 1; }
    if grep -q '^OWNER_CHAT_ID=' "$env_file"; then
        sed -i -E "s/^OWNER_CHAT_ID=.*/OWNER_CHAT_ID=$owner/" "$env_file"
    else
        printf '\nOWNER_CHAT_ID=%s\n' "$owner" >> "$env_file"
    fi
fi
if ! grep -Eq '^OWNER_CHAT_ID=-?[0-9]+' "$env_file"; then
    echo "Pass your Telegram id: sudo bash $0 123456789" >&2
    exit 1
fi

install -d -m 0755 /usr/local/lib/payping
install -m 0755 payping-watchdog.py /usr/local/lib/payping/payping-watchdog.py
# The service units now name payping-alert@ in OnFailure=, so install the current copies.
install -m 0644 payping.service payping-alert@.service payping-watchdog.service \
    payping-watchdog.timer /etc/systemd/system/
if [[ -f /etc/systemd/system/payping-backup.service ]]; then
    install -m 0644 payping-backup.service /etc/systemd/system/
fi
if [[ -f /etc/systemd/system/payping-update.service ]]; then
    install -m 0644 payping-update.service /etc/systemd/system/
fi
systemctl daemon-reload
# The bot reads OWNER_CHAT_ID at startup. Restart it before the watchdog's first check.
systemctl restart payping.service
systemctl enable --now payping-watchdog.timer

set -a; . "$env_file"; set +a
if python3 /usr/local/lib/payping/payping-watchdog.py --test; then
    echo "Alerts enabled: a test message was sent to Telegram."
else
    echo "Could not send the test message; check BOT_TOKEN and OWNER_CHAT_ID in $env_file" >&2
    exit 1
fi
