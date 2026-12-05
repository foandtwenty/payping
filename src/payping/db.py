from __future__ import annotations

import json
import secrets
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from payping.models import FxRatesSnapshot, SnoozedReminder, Space, Subscription

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS spaces (
    chat_id INTEGER PRIMARY KEY,
    chat_type TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    thread_id INTEGER,
    timezone TEXT NOT NULL DEFAULT 'Europe/Moscow',
    reminder_hour INTEGER NOT NULL DEFAULT 10,
    reminder_minute INTEGER NOT NULL DEFAULT 0,
    base_currency TEXT NOT NULL DEFAULT 'RUB',
    group_edit_policy TEXT NOT NULL DEFAULT 'all',
    is_active INTEGER NOT NULL DEFAULT 1,
    invite_token TEXT UNIQUE NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL REFERENCES spaces(chat_id) ON DELETE CASCADE,
    created_by_user_id INTEGER NOT NULL,
    created_by_name TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    amount_minor INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'RUB',
    billing_period TEXT NOT NULL DEFAULT 'monthly',
    next_billing_date TEXT NOT NULL,
    anchor_day INTEGER NOT NULL,
    remind_days TEXT NOT NULL DEFAULT '[2, 0]',
    payment_method TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    promo_end_date TEXT,
    promo_after_amount_minor INTEGER,
    is_paused INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_subscriptions_chat_date
    ON subscriptions(chat_id, is_paused, next_billing_date);

CREATE TABLE IF NOT EXISTS sent_reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    billing_date TEXT NOT NULL,
    days_before INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'billing',
    sent_at TEXT NOT NULL,
    UNIQUE(subscription_id, billing_date, days_before, kind)
);

CREATE TABLE IF NOT EXISTS snoozed_reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    chat_id INTEGER NOT NULL,
    fire_at_utc TEXT NOT NULL,
    fired INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_snoozed_due
    ON snoozed_reminders(fired, fire_at_utc);

CREATE TABLE IF NOT EXISTS fx_rates (
    base TEXT PRIMARY KEY,
    rates_json TEXT NOT NULL,
    fetched_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payment_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    chat_id INTEGER NOT NULL,
    paid_by_user_id INTEGER NOT NULL,
    paid_for_date TEXT NOT NULL,
    amount_minor INTEGER NOT NULL,
    currency TEXT NOT NULL,
    paid_at_utc TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _row_to_space(row: aiosqlite.Row) -> Space:
    return Space(
        chat_id=row["chat_id"],
        chat_type=row["chat_type"],
        title=row["title"],
        thread_id=row["thread_id"],
        timezone=row["timezone"],
        reminder_hour=row["reminder_hour"],
        reminder_minute=row["reminder_minute"],
        base_currency=row["base_currency"],
        group_edit_policy=row["group_edit_policy"],
        is_active=bool(row["is_active"]),
        invite_token=row["invite_token"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_sub(row: aiosqlite.Row) -> Subscription:
    return Subscription(
        id=row["id"],
        chat_id=row["chat_id"],
        created_by_user_id=row["created_by_user_id"],
        created_by_name=row["created_by_name"],
        name=row["name"],
        amount_minor=row["amount_minor"],
        currency=row["currency"],
        billing_period=row["billing_period"],
        next_billing_date=date.fromisoformat(row["next_billing_date"]),
        anchor_day=row["anchor_day"],
        remind_days=json.loads(row["remind_days"]),
        payment_method=row["payment_method"],
        note=row["note"],
        promo_end_date=(
            date.fromisoformat(row["promo_end_date"]) if row["promo_end_date"] else None
        ),
        promo_after_amount_minor=row["promo_after_amount_minor"],
        is_paused=bool(row["is_paused"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class Database:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    # ── Spaces ──────────────────────────────────────────────────────────

    async def ensure_space(
        self,
        chat_id: int,
        chat_type: str,
        title: str = "",
        thread_id: int | None = None,
    ) -> Space:
        now = _now_iso()
        existing = await self.get_space(chat_id)
        if existing is not None:
            if (
                (title and title != existing.title)
                or existing.chat_type != chat_type
                or not existing.is_active
            ):
                await self.conn.execute(
                    """
                    UPDATE spaces
                    SET chat_type = ?, title = ?, is_active = 1, updated_at = ?
                    WHERE chat_id = ?
                    """,
                    (chat_type, title or existing.title, now, chat_id),
                )
                await self.conn.commit()
                return (await self.get_space(chat_id)) or existing
            return existing

        token = secrets.token_hex(8)
        await self.conn.execute(
            """
            INSERT INTO spaces (
                chat_id, chat_type, title, thread_id, timezone,
                reminder_hour, reminder_minute, base_currency,
                group_edit_policy, is_active, invite_token, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, 'Europe/Moscow', 10, 0, 'RUB', 'all', 1, ?, ?, ?)
            """,
            (chat_id, chat_type, title, thread_id, token, now, now),
        )
        await self.conn.commit()
        space = await self.get_space(chat_id)
        assert space is not None
        return space

    async def get_space(self, chat_id: int) -> Space | None:
        async with self.conn.execute(
            "SELECT * FROM spaces WHERE chat_id = ?", (chat_id,)
        ) as cur:
            row = await cur.fetchone()
            return _row_to_space(row) if row else None

    async def get_space_by_token(self, token: str) -> Space | None:
        async with self.conn.execute(
            "SELECT * FROM spaces WHERE invite_token = ?", (token,)
        ) as cur:
            row = await cur.fetchone()
            return _row_to_space(row) if row else None

    async def list_active_spaces(self) -> list[Space]:
        async with self.conn.execute(
            "SELECT * FROM spaces WHERE is_active = 1"
        ) as cur:
            rows = await cur.fetchall()
            return [_row_to_space(r) for r in rows]

    async def update_space(self, chat_id: int, **fields: Any) -> Space | None:
        allowed = {
            "title",
            "thread_id",
            "timezone",
            "reminder_hour",
            "reminder_minute",
            "base_currency",
            "group_edit_policy",
            "is_active",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return await self.get_space(chat_id)
        updates["updated_at"] = _now_iso()
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [chat_id]
        await self.conn.execute(f"UPDATE spaces SET {cols} WHERE chat_id = ?", params)
        await self.conn.commit()
        return await self.get_space(chat_id)

    async def migrate_chat(self, old_chat_id: int, new_chat_id: int) -> None:
        """Safely migrate a Telegram group to a supergroup without losing data."""
        if old_chat_id == new_chat_id:
            return
        old_space = await self.get_space(old_chat_id)
        if old_space is None:
            return
        now = _now_iso()
        await self.conn.execute("PRAGMA foreign_keys = OFF")
        try:
            existing_new = await self.get_space(new_chat_id)
            if existing_new is None:
                await self.conn.execute(
                    """
                    UPDATE spaces
                    SET chat_id = ?, chat_type = 'supergroup', updated_at = ?
                    WHERE chat_id = ?
                    """,
                    (new_chat_id, now, old_chat_id),
                )
            else:
                await self.conn.execute("DELETE FROM spaces WHERE chat_id = ?", (old_chat_id,))
            await self.conn.execute(
                "UPDATE subscriptions SET chat_id = ?, updated_at = ? WHERE chat_id = ?",
                (new_chat_id, now, old_chat_id),
            )
            await self.conn.execute(
                "UPDATE snoozed_reminders SET chat_id = ? WHERE chat_id = ?",
                (new_chat_id, old_chat_id),
            )
            await self.conn.execute(
                "UPDATE payment_history SET chat_id = ? WHERE chat_id = ?",
                (new_chat_id, old_chat_id),
            )
            await self.conn.commit()
        finally:
            await self.conn.execute("PRAGMA foreign_keys = ON")

    # ── Subscriptions ───────────────────────────────────────────────────

    async def create_subscription(
        self,
        *,
        chat_id: int,
        created_by_user_id: int,
        created_by_name: str,
        name: str,
        amount_minor: int,
        currency: str,
        billing_period: str,
        next_billing_date: date,
        anchor_day: int,
        remind_days: list[int],
        payment_method: str = "",
        note: str = "",
        promo_end_date: date | None = None,
        promo_after_amount_minor: int | None = None,
    ) -> Subscription:
        now = _now_iso()
        remind_json = json.dumps(sorted(set(remind_days), reverse=True))
        cur = await self.conn.execute(
            """
            INSERT INTO subscriptions (
                chat_id, created_by_user_id, created_by_name, name, amount_minor,
                currency, billing_period, next_billing_date, anchor_day, remind_days,
                payment_method, note, promo_end_date, promo_after_amount_minor,
                is_paused, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                chat_id,
                created_by_user_id,
                created_by_name,
                name.strip(),
                amount_minor,
                currency.upper(),
                billing_period,
                next_billing_date.isoformat(),
                anchor_day,
                remind_json,
                payment_method.strip(),
                note.strip(),
                promo_end_date.isoformat() if promo_end_date else None,
                promo_after_amount_minor,
                now,
                now,
            ),
        )
        await self.conn.commit()
        sub = await self.get_subscription(int(cur.lastrowid))  # type: ignore[arg-type]
        assert sub is not None
        return sub

    async def get_subscription(self, sub_id: int) -> Subscription | None:
        async with self.conn.execute(
            "SELECT * FROM subscriptions WHERE id = ?", (sub_id,)
        ) as cur:
            row = await cur.fetchone()
            return _row_to_sub(row) if row else None

    async def list_subscriptions(self, chat_id: int) -> list[Subscription]:
        async with self.conn.execute(
            """
            SELECT * FROM subscriptions
            WHERE chat_id = ?
            ORDER BY is_paused ASC, next_billing_date ASC, id ASC
            """,
            (chat_id,),
        ) as cur:
            rows = await cur.fetchall()
            return [_row_to_sub(r) for r in rows]

    async def update_subscription(self, sub_id: int, **fields: Any) -> Subscription | None:
        allowed = {
            "name",
            "amount_minor",
            "currency",
            "billing_period",
            "next_billing_date",
            "anchor_day",
            "remind_days",
            "payment_method",
            "note",
            "promo_end_date",
            "promo_after_amount_minor",
            "is_paused",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k in {"next_billing_date", "promo_end_date"} and isinstance(v, date):
                updates[k] = v.isoformat()
            elif k == "remind_days" and isinstance(v, list):
                updates[k] = json.dumps(sorted(set(v), reverse=True))
            elif k == "currency" and isinstance(v, str):
                updates[k] = v.upper()
            elif k == "is_paused" and isinstance(v, bool):
                updates[k] = int(v)
            else:
                updates[k] = v

        if not updates:
            return await self.get_subscription(sub_id)
        updates["updated_at"] = _now_iso()
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [sub_id]
        await self.conn.execute(f"UPDATE subscriptions SET {cols} WHERE id = ?", params)
        await self.conn.commit()
        return await self.get_subscription(sub_id)

    async def delete_subscription(self, sub_id: int, chat_id: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM subscriptions WHERE id = ? AND chat_id = ?",
            (sub_id, chat_id),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    # ── Reminders & History ─────────────────────────────────────────────

    async def was_reminder_sent(
        self,
        subscription_id: int,
        billing_date: date,
        days_before: int,
        kind: str = "billing",
    ) -> bool:
        async with self.conn.execute(
            """
            SELECT 1 FROM sent_reminders
            WHERE subscription_id = ? AND billing_date = ? AND days_before = ? AND kind = ?
            """,
            (subscription_id, billing_date.isoformat(), days_before, kind),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def mark_reminder_sent(
        self,
        subscription_id: int,
        billing_date: date,
        days_before: int,
        kind: str = "billing",
    ) -> None:
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO sent_reminders (
                subscription_id, billing_date, days_before, kind, sent_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (subscription_id, billing_date.isoformat(), days_before, kind, _now_iso()),
        )
        await self.conn.commit()

    async def add_snooze(
        self,
        subscription_id: int,
        chat_id: int,
        fire_at_utc: datetime,
    ) -> int:
        cur = await self.conn.execute(
            """
            INSERT INTO snoozed_reminders (subscription_id, chat_id, fire_at_utc, fired)
            VALUES (?, ?, ?, 0)
            """,
            (subscription_id, chat_id, fire_at_utc.astimezone(UTC).isoformat()),
        )
        await self.conn.commit()
        return int(cur.lastrowid)  # type: ignore[arg-type]

    async def list_due_snoozes(self, now_utc: datetime) -> list[SnoozedReminder]:
        async with self.conn.execute(
            """
            SELECT * FROM snoozed_reminders
            WHERE fired = 0 AND fire_at_utc <= ?
            ORDER BY fire_at_utc ASC
            """,
            (now_utc.astimezone(UTC).isoformat(),),
        ) as cur:
            rows = await cur.fetchall()
            return [
                SnoozedReminder(
                    id=r["id"],
                    subscription_id=r["subscription_id"],
                    chat_id=r["chat_id"],
                    fire_at_utc=datetime.fromisoformat(r["fire_at_utc"]),
                    fired=bool(r["fired"]),
                )
                for r in rows
            ]

    async def mark_snooze_fired(self, snooze_id: int) -> None:
        await self.conn.execute(
            "UPDATE snoozed_reminders SET fired = 1 WHERE id = ?",
            (snooze_id,),
        )
        await self.conn.commit()

    async def record_payment(
        self,
        sub: Subscription,
        paid_by_user_id: int,
        paid_for_date: date,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO payment_history (
                subscription_id, chat_id, paid_by_user_id,
                paid_for_date, amount_minor, currency, paid_at_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sub.id,
                sub.chat_id,
                paid_by_user_id,
                paid_for_date.isoformat(),
                sub.amount_minor,
                sub.currency,
                _now_iso(),
            ),
        )
        await self.conn.commit()

    # ── FX Rates ────────────────────────────────────────────────────────

    async def get_fx_rates(self, base: str = "USD") -> FxRatesSnapshot | None:
        async with self.conn.execute(
            "SELECT * FROM fx_rates WHERE base = ?", (base.upper(),)
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            return FxRatesSnapshot(
                base=row["base"],
                rates=json.loads(row["rates_json"]),
                fetched_at_utc=datetime.fromisoformat(row["fetched_at_utc"]),
                is_fallback=False,
            )

    async def save_fx_rates(self, snapshot: FxRatesSnapshot) -> None:
        await self.conn.execute(
            """
            INSERT INTO fx_rates (base, rates_json, fetched_at_utc)
            VALUES (?, ?, ?)
            ON CONFLICT(base) DO UPDATE SET
                rates_json = excluded.rates_json,
                fetched_at_utc = excluded.fetched_at_utc
            """,
            (
                snapshot.base.upper(),
                json.dumps(snapshot.rates),
                snapshot.fetched_at_utc.astimezone(UTC).isoformat(),
            ),
        )
        await self.conn.commit()
