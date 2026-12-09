#!/usr/bin/env bash
# Daily encrypted PayPing backup: snapshot -> age -> local rotation -> optional off-site copy.
set -euo pipefail

: "${PAYPING_BACKUP_RECIPIENT:?Set PAYPING_BACKUP_RECIPIENT (age public key) in /etc/payping/backup.env}"
DB_PATH="${DB_PATH:-/var/lib/payping/payping.db}"
BACKUP_DIR="${PAYPING_BACKUP_DIR:-/var/backups/payping}"
KEEP="${PAYPING_BACKUP_KEEP:-14}"
BACKUP_TOOL="${PAYPING_BACKUP_TOOL:-/usr/local/lib/payping/backup-sqlite.py}"

install -d -m 0700 "$BACKUP_DIR"
target="$BACKUP_DIR/payping-$(date -u +%Y%m%d-%H%M%S).sqlite.age"
python3 "$BACKUP_TOOL" --db "$DB_PATH" --recipient "$PAYPING_BACKUP_RECIPIENT" --out "$target"
echo "Backup written: $target"

# Keep only the newest $KEEP local copies.
mapfile -t old < <(ls -1t "$BACKUP_DIR"/payping-*.sqlite.age 2>/dev/null | tail -n +"$((KEEP + 1))")
for file in "${old[@]}"; do
    rm -f -- "$file"
done

# Off-site copy, e.g. PAYPING_BACKUP_RCLONE_REMOTE=b2:my-bucket/payping
if [[ -n "${PAYPING_BACKUP_RCLONE_REMOTE:-}" ]]; then
    rclone copy --immutable "$target" "$PAYPING_BACKUP_RCLONE_REMOTE"
    echo "Copied off-site to $PAYPING_BACKUP_RCLONE_REMOTE"
fi
