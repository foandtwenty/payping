from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from payping.monitoring import OwnerAlerts, RunMarker
from payping.scheduler import ReminderScheduler

ROOT = Path(__file__).resolve().parents[1]


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> None:
        self.sent.append(kwargs)


async def test_alerts_are_rate_limited_and_escaped():
    bot = FakeBot()
    alerts = OwnerAlerts(bot, 7)  # type: ignore[arg-type]
    assert await alerts.error("напоминания", ValueError("<boom>"))
    assert not await alerts.error("напоминания", ValueError("again"))
    assert await alerts.error("напоминания", KeyError("other kind"))
    assert len(bot.sent) == 2
    assert bot.sent[0]["chat_id"] == 7
    assert "ValueError" in bot.sent[0]["text"]
    assert "boom" not in bot.sent[0]["text"]


async def test_alerts_without_owner_do_nothing():
    bot = FakeBot()
    assert not await OwnerAlerts(bot, None).send("x", "title")  # type: ignore[arg-type]
    assert bot.sent == []


def test_run_marker_detects_unclean_stop(tmp_path):
    marker = RunMarker(tmp_path / "payping.running")
    assert marker.start() is None
    marker.clear()
    assert marker.start() is None  # clean stop before
    assert marker.start() is not None  # crashed without clear()


async def test_scheduler_writes_heartbeat_and_alerts_on_failure(db, tmp_path, monkeypatch):
    bot = FakeBot()
    beat = tmp_path / "state" / "scheduler.heartbeat"
    alerts = OwnerAlerts(bot, 1)  # type: ignore[arg-type]
    scheduler = ReminderScheduler(bot, db, alerts=alerts, heartbeat_path=beat)  # type: ignore[arg-type]
    await db.ensure_space(42, "private")
    await scheduler.run_once(datetime(2027, 1, 1, 7, tzinfo=UTC))
    assert beat.exists()

    async def broken(space, now):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(scheduler, "_process_space", broken)
    await db.update_space(42, reminder_hour=11)
    await scheduler.run_once(datetime(2027, 1, 1, 7, 1, tzinfo=UTC))
    assert len(bot.sent) == 1
    assert "RuntimeError" in bot.sent[0]["text"]
    assert "database is locked" not in bot.sent[0]["text"]


def _watchdog(monkeypatch, tmp_path):
    monkeypatch.setenv("PAYPING_WATCHDOG_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("PAYPING_HEARTBEAT", str(tmp_path / "beat"))
    monkeypatch.setenv("PAYPING_BACKUP_DIR", str(tmp_path / "backups"))
    spec = importlib.util.spec_from_file_location("watchdog", ROOT / "deploy" / "payping-watchdog.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sent: list[str] = []
    module.send = lambda text: sent.append(text) or True
    return module, sent


def test_watchdog_alerts_once_then_reports_recovery(monkeypatch, tmp_path):
    wd, sent = _watchdog(monkeypatch, tmp_path)
    active = {"payping.service": True}
    wd.unit_active = lambda unit: active[unit]
    wd.unit_enabled = lambda unit: True
    (tmp_path / "backups").mkdir()
    backup = tmp_path / "backups" / "payping-1.sqlite.age"
    backup.touch()
    beat = tmp_path / "beat"
    beat.touch()
    now = beat.stat().st_mtime

    wd.check(now + 60)
    assert sent == []

    wd.check(now + 15 * 60)  # scheduler silent for 15 minutes: confirm on the next check
    assert sent == []
    wd.check(now + 20 * 60)
    assert len(sent) == 1 and "Напоминания не уходят" in sent[0]
    wd.check(now + 25 * 60)
    assert len(sent) == 1  # not repeated

    active["payping.service"] = False
    wd.check(now + 30 * 60)
    assert len(sent) == 1
    wd.check(now + 35 * 60)
    assert "Бот не запущен" in sent[-1]

    active["payping.service"] = True
    beat.touch()
    wd.check(beat.stat().st_mtime + 60)
    assert {"Бот снова запущен.", "Напоминания снова уходят."} <= set(sent)


def test_watchdog_reports_missing_and_stale_backups(monkeypatch, tmp_path):
    wd, sent = _watchdog(monkeypatch, tmp_path)
    wd.unit_active = lambda unit: True
    enabled = {"payping-backup.timer": False}
    wd.unit_enabled = lambda unit: enabled[unit]
    beat = tmp_path / "beat"
    beat.touch()
    now = beat.stat().st_mtime
    wd.check(now)
    assert "Бэкапы не включены" in sent[-1]

    enabled["payping-backup.timer"] = True
    (tmp_path / "state.json").unlink()
    wd.check(now)
    assert "Нет свежего бэкапа (ни одного)" in sent[-1]


def test_watchdog_ignores_a_restart_between_checks(monkeypatch, tmp_path):
    wd, sent = _watchdog(monkeypatch, tmp_path)
    active = {"payping.service": False}
    wd.unit_active = lambda unit: active[unit]
    wd.unit_enabled = lambda unit: True
    (tmp_path / "backups").mkdir()
    (tmp_path / "backups" / "payping-1.sqlite.age").touch()
    beat = tmp_path / "beat"
    beat.touch()
    now = beat.stat().st_mtime
    wd.check(now)  # caught the bot mid-restart
    active["payping.service"] = True
    wd.check(now + 5 * 60)
    assert sent == []
    assert wd.load_state() == {}
