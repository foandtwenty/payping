#!/usr/bin/env python3
"""PayPing watchdog: tell the owner in Telegram when the bot, its reminders or backups stop.

Runs as root from payping-watchdog.timer every 5 minutes, and from payping-alert@.service when
a PayPing unit fails. Standard library only. Reads BOT_TOKEN and OWNER_CHAT_ID from
/etc/payping/payping.env (through systemd's EnvironmentFile).

    payping-watchdog.py              check everything, alert on new problems and recoveries
    payping-watchdog.py --failed U   report that systemd unit U failed
    payping-watchdog.py --test       send a test message
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

STATE_FILE = Path(os.environ.get("PAYPING_WATCHDOG_STATE", "/var/lib/payping-watchdog/state.json"))
DB_PATH = Path(os.environ.get("DB_PATH", "/var/lib/payping/payping.db"))
HEARTBEAT = Path(os.environ.get("PAYPING_HEARTBEAT", str(DB_PATH.parent / "scheduler.heartbeat")))
BACKUP_DIR = Path(os.environ.get("PAYPING_BACKUP_DIR", "/var/backups/payping"))
HEARTBEAT_MAX_AGE = int(os.environ.get("PAYPING_HEARTBEAT_MAX_AGE", "600"))
BACKUP_MAX_AGE = int(os.environ.get("PAYPING_BACKUP_MAX_AGE", str(30 * 60 * 60)))
REPEAT_AFTER = int(os.environ.get("PAYPING_ALERT_REPEAT", str(24 * 60 * 60)))
# A restart or a deploy stops the bot for a few seconds. Alert only about a problem that is
# still there on the next check, 5 minutes later.
CONFIRM_AFTER = int(os.environ.get("PAYPING_ALERT_CONFIRM", str(4 * 60)))
NEEDS_CONFIRMATION = {"service", "scheduler"}
SERVICE = "payping.service"


def send(text: str) -> bool:
    token = os.environ.get("BOT_TOKEN", "")
    chat_id = os.environ.get("OWNER_CHAT_ID", "")
    if not token or not chat_id:
        print("BOT_TOKEN or OWNER_CHAT_ID is not set; cannot alert", file=sys.stderr)
        return False
    body = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": f"PayPing · {socket.gethostname()}\n{text}"}
    ).encode()
    try:
        with urllib.request.urlopen(
            f"https://api.telegram.org/bot{token}/sendMessage", data=body, timeout=20
        ) as response:
            return response.status == 200
    except OSError as exc:
        print(f"Telegram alert failed: {exc}", file=sys.stderr)
        return False


def journal_tail(unit: str, lines: int = 8) -> str:
    try:
        out = subprocess.run(
            ["journalctl", "-u", unit, "-n", str(lines), "--no-pager", "-o", "cat"],
            capture_output=True,
            check=False,
            text=True,
            timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.strip()[-1500:]


def unit_active(unit: str) -> bool:
    """True while the unit runs or is in the middle of a (re)start or stop."""
    result = subprocess.run(
        ["systemctl", "is-active", unit], capture_output=True, check=False, text=True
    )
    return result.stdout.strip() in {"active", "activating", "deactivating", "reloading"}


def unit_enabled(unit: str) -> bool:
    result = subprocess.run(["systemctl", "is-enabled", "--quiet", unit], check=False)
    return result.returncode == 0


def age(path: Path, now: float) -> float | None:
    try:
        return now - path.stat().st_mtime
    except FileNotFoundError:
        return None


def newest_backup_age(now: float) -> float | None:
    ages = [now - p.stat().st_mtime for p in BACKUP_DIR.glob("payping-*.sqlite.age")]
    return min(ages) if ages else None


def hours(seconds: float) -> str:
    return f"{seconds / 3600:.0f} ч" if seconds >= 3600 else f"{seconds / 60:.0f} мин"


def find_problems(now: float) -> dict[str, str]:
    """Return {problem key: message} for everything that is wrong right now."""
    problems: dict[str, str] = {}
    if not unit_active(SERVICE):
        problems["service"] = "Бот не запущен.\n" + journal_tail(SERVICE)
    else:
        beat = age(HEARTBEAT, now)
        if beat is None or beat > HEARTBEAT_MAX_AGE:
            silent = "давно" if beat is None else hours(beat)
            problems["scheduler"] = (
                f"Напоминания не уходят: планировщик молчит {silent}.\n" + journal_tail(SERVICE)
            )
    if not unit_enabled("payping-backup.timer"):
        problems["backup"] = "Бэкапы не включены. Запусти: sudo bash deploy/setup-backups.sh"
    else:
        backup = newest_backup_age(now)
        if backup is None or backup > BACKUP_MAX_AGE:
            when = "ни одного" if backup is None else f"последний {hours(backup)} назад"
            problems["backup"] = f"Нет свежего бэкапа ({when}).\n" + journal_tail(
                "payping-backup.service"
            )
    return problems


RECOVERED = {
    "service": "Бот снова запущен.",
    "scheduler": "Напоминания снова уходят.",
    "backup": "Бэкап снова в порядке.",
}


def load_state() -> dict[str, float]:
    try:
        data = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in data.items() if isinstance(v, (int, float))}


def save_state(state: dict[str, float]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_FILE)


def check(now: float | None = None) -> int:
    now = time.time() if now is None else now
    state = load_state()
    problems = find_problems(now)
    for key, message in problems.items():
        first_seen = state.setdefault(f"seen:{key}", now)
        if key in NEEDS_CONFIRMATION and now - first_seen < CONFIRM_AFTER:
            continue
        last = state.get(key)
        if last is None or now - last >= REPEAT_AFTER:
            if send(message):
                state[key] = now
            elif last is None:
                state[key] = 0.0  # remember the problem so a recovery is reported later
    # While the bot is down the scheduler cannot be judged, so keep its alert open.
    unknown = {"scheduler"} if "service" in problems else set()
    for key in [k for k in state if k.removeprefix("seen:") not in problems.keys() | unknown]:
        if key in RECOVERED and state[key] > 0:
            send(RECOVERED[key])
        del state[key]
    save_state(state)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--failed", metavar="UNIT")
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()
    if args.test:
        return 0 if send("Проверка связи: оповещения работают.") else 1
    if args.failed:
        unit = args.failed
        names = {
            "payping.service": "Бот упал",
            "payping-backup.service": "Бэкап не сделан",
            "payping-update.service": "Обновление не установилось",
        }
        title = names.get(unit, f"Сбой {unit}")
        return 0 if send(f"{title}.\n{journal_tail(unit)}") else 1
    return check()


if __name__ == "__main__":
    raise SystemExit(main())
