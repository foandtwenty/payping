#!/usr/bin/env bash
# Install the daily encrypted PayPing backup timer. Safe to run again after updates.
set -euo pipefail
umask 022

[[ $EUID -eq 0 ]] || { echo "Run as root" >&2; exit 1; }
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if ! command -v age >/dev/null; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends age
fi

install -d -m 0755 /usr/local/lib/payping
install -m 0644 backup-sqlite.py /usr/local/lib/payping/backup-sqlite.py
install -m 0755 payping-backup.sh /usr/local/sbin/payping-backup
install -m 0644 payping-backup.service payping-backup.timer /etc/systemd/system/

env_file=/etc/payping/backup.env
if [[ ! -f $env_file ]]; then
    install -d -m 0750 /etc/payping
    install -m 0600 /dev/null "$env_file"
    cat > "$env_file" <<'CONF'
# age public key (age1...). Keep the private key OFF this server.
PAYPING_BACKUP_RECIPIENT=
# Where encrypted copies are kept and how many to keep.
PAYPING_BACKUP_DIR=/var/backups/payping
PAYPING_BACKUP_KEEP=14
# Optional off-site copy through rclone, e.g. b2:my-bucket/payping
PAYPING_BACKUP_RCLONE_REMOTE=
CONF
fi
systemctl daemon-reload

if ! grep -Eq '^PAYPING_BACKUP_RECIPIENT=age1' "$env_file"; then
    echo "Put your age public key into $env_file and run this script again."
    exit 0
fi
recipient=$(sed -nE 's/^PAYPING_BACKUP_RECIPIENT=//p' "$env_file" | tail -n 1)
# age-keygen 1.4+ makes post-quantum keys (age1pq1...) by default, and Debian's age cannot
# encrypt to them. Check the key with the installed age before enabling the timer.
if ! printf '' | age --encrypt --recipient "$recipient" >/dev/null 2>&1; then
    echo "age on this server cannot use the key in $env_file." >&2
    if [[ $recipient == age1pq1* ]]; then
        echo "It is a post-quantum key. Make a classic one: age-keygen -pq=false -o key.txt" >&2
    fi
    exit 1
fi
systemctl enable --now payping-backup.timer
systemctl start payping-backup.service
echo "Daily backups enabled. Check: journalctl -u payping-backup.service"
