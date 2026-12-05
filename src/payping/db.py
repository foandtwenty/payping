from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from payping.dates import advance_billing_date
from payping.models import FxRatesSnapshot, SnoozedReminder, Space, Subscription, validated_rates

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

CREATE TRIGGER IF NOT EXISTS clear_changed_snoozes
AFTER UPDATE OF next_billing_date, is_paused ON subscriptions
WHEN NEW.next_billing_date != OLD.next_billing_date OR NEW.is_paused != OLD.is_paused
BEGIN
    DELETE FROM snoozed_reminders WHERE subscription_id = NEW.id;
END;

CREATE TABLE IF NOT EXISTS fx_rates (
    base TEXT PRIMARY KEY,
    rates_json TEXT NOT NULL,
    fetched_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snoozed_chat ON snoozed_reminders(chat_id);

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
CREATE INDEX IF NOT EXISTS idx_paid_occurrence ON payment_history(subscription_id, paid_for_date);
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
        self._memory = str(path) == ":memory:"
        self._dsn = f"file:payping-{secrets.token_hex(12)}?mode=memory&cache=shared" if self._memory else str(path)
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._dsn, uri=self._memory, isolation_level=None)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    @asynccontextmanager
    async def scheduler_slot(self) -> AsyncIterator[bool]:
        # A separate database holds the worker lock during delivery without blocking payment edits.
        lock_db = (
            self._dsn.replace("?mode=", "-scheduler?mode=")
            if self._memory
            else str(self._path) + ".scheduler.lock"
        )
        async with aiosqlite.connect(lock_db, uri=self._memory, timeout=0) as conn:
            try:
                await conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode & 0xFF not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise
                yield False
                return
            try:
                yield True
            finally:
                await conn.rollback()

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        # A separate connection prevents unrelated handlers from committing a partial transaction.
        async with aiosqlite.connect(self._dsn, uri=self._memory, timeout=5) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys = ON")
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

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
            ON CONFLICT(chat_id) DO NOTHING
            """,
            (chat_id, chat_type, title, thread_id, token, now, now),
        )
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
        return await self.get_space(chat_id)

    async def migrate_chat(self, old_chat_id: int, new_chat_id: int) -> None:
        """Safely migrate a Telegram group to a supergroup without losing data."""
        if old_chat_id == new_chat_id:
            return
        async with self._transaction() as conn:
            async with conn.execute("SELECT * FROM spaces WHERE chat_id=?", (old_chat_id,)) as cur:
                old = await cur.fetchone()
            if old is None:
                return
            async with conn.execute("SELECT * FROM spaces WHERE chat_id=?", (new_chat_id,)) as cur:
                destination = await cur.fetchone()
            await conn.execute("PRAGMA defer_foreign_keys = ON")
            if destination is None:
                await conn.execute(
                    "UPDATE spaces SET chat_id=?, chat_type='supergroup', updated_at=? WHERE chat_id=?",
                    (new_chat_id, _now_iso(), old_chat_id),
                )
            for table in ("subscriptions", "snoozed_reminders", "payment_history"):
                await conn.execute(
                    f"UPDATE {table} SET chat_id=? WHERE chat_id=?", (new_chat_id, old_chat_id)
                )
            if destination is not None:
                await conn.execute("DELETE FROM spaces WHERE chat_id=?", (old_chat_id,))
                await conn.execute(
                    """UPDATE spaces SET timezone=?, reminder_hour=?, reminder_minute=?,
                       base_currency=?, group_edit_policy=?, invite_token=?, updated_at=?
                       WHERE chat_id=?""",
                    (
                        old["timezone"],
                        old["reminder_hour"],
                        old["reminder_minute"],
                        old["base_currency"],
                        "admins"
                        if "admins" in (old["group_edit_policy"], destination["group_edit_policy"])
                        else "all",
                        old["invite_token"],
                        _now_iso(),
                        new_chat_id,
                    ),
                )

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
        async with self.conn.execute(
            """
            INSERT INTO subscriptions (
                chat_id, created_by_user_id, created_by_name, name, amount_minor,
                currency, billing_period, next_billing_date, anchor_day, remind_days,
                payment_method, note, promo_end_date, promo_after_amount_minor,
                is_paused, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?) RETURNING *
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
        ) as cur:
            row = await cur.fetchone()
            assert row is not None
            return _row_to_sub(row)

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

    async def update_subscription(self, sub_id: int, *, expected: Subscription | None = None, **fields: Any) -> Subscription | None:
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
        condition = "id = ?"
        if expected is not None:
            condition += " AND chat_id = ? AND updated_at = ?"
            params.extend((expected.chat_id, expected.updated_at))
        async with self.conn.execute(
            f"UPDATE subscriptions SET {cols} WHERE {condition} RETURNING *", params
        ) as cur:
            row = await cur.fetchone()
            return _row_to_sub(row) if row else None

    async def delete_subscription(self, sub_id: int, chat_id: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM subscriptions WHERE id = ? AND chat_id = ?",
            (sub_id, chat_id),
        )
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
        await self.mark_reminders_sent([(subscription_id, billing_date, days_before, kind)])

    async def mark_reminders_sent(self, delivered: list[tuple[int, date, int, str]]) -> None:
        now = _now_iso()
        async with self._transaction() as conn:
            await conn.executemany(
                """INSERT OR IGNORE INTO sent_reminders
                   (subscription_id, billing_date, days_before, kind, sent_at)
                   SELECT id, ?, ?, ?, ? FROM subscriptions WHERE id=?""",
                [
                    (day.isoformat(), before, kind, now, sub_id)
                    for sub_id, day, before, kind in delivered
                ],
            )

    async def add_snooze(
        self,
        subscription_id: int,
        chat_id: int,
        fire_at_utc: datetime,
        expected_date: date | None = None,
    ) -> int | None:
        async with self._transaction() as conn:
            async with conn.execute(
                """SELECT next_billing_date FROM subscriptions
                   WHERE id=? AND chat_id=? AND is_paused=0""",
                (subscription_id, chat_id),
            ) as cur:
                row = await cur.fetchone()
            if not row or (expected_date and row[0] != expected_date.isoformat()):
                return None
            await conn.execute(
                "DELETE FROM snoozed_reminders WHERE subscription_id=?", (subscription_id,)
            )
            cur = await conn.execute(
                "INSERT INTO snoozed_reminders(subscription_id,chat_id,fire_at_utc) VALUES (?,?,?)",
                (subscription_id, chat_id, fire_at_utc.astimezone(UTC).isoformat()),
            )
            await conn.execute(
                "UPDATE subscriptions SET updated_at=? WHERE id=?", (_now_iso(), subscription_id)
            )
            return cur.lastrowid

    async def snoozed_subscriptions(self, chat_id: int, local_midnight: datetime) -> set[int]:
        async with self.conn.execute(
            """SELECT subscription_id FROM snoozed_reminders
               WHERE chat_id=? AND (fired=0 OR fire_at_utc>=?)""",
            (chat_id, local_midnight.astimezone(UTC).isoformat()),
        ) as cur:
            return {row[0] for row in await cur.fetchall()}

    async def reminders_sent_for_day(
        self, chat_id: int, today: date
    ) -> set[tuple[int, str, int, str]]:
        async with self.conn.execute(
            """SELECT r.subscription_id, r.billing_date, r.days_before, r.kind
               FROM subscriptions s JOIN sent_reminders r ON r.subscription_id=s.id
               WHERE s.chat_id=? AND r.billing_date >= ? AND r.billing_date <= date(?, '+365 days')
                 AND julianday(r.billing_date) - julianday(?) = r.days_before""",
            (chat_id, today.isoformat(), today.isoformat(), today.isoformat()),
        ) as cur:
            return {tuple(row) for row in await cur.fetchall()}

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

    async def pending_snooze_subscription(self, snooze: SnoozedReminder) -> Subscription | None:
        async with self.conn.execute(
            """SELECT s.* FROM subscriptions s JOIN snoozed_reminders r ON r.subscription_id=s.id
               WHERE r.id=? AND r.fired=0 AND s.chat_id=r.chat_id AND r.chat_id=? AND s.is_paused=0""",
            (snooze.id, snooze.chat_id),
        ) as cur:
            row = await cur.fetchone()
            return _row_to_sub(row) if row else None

    async def mark_snooze_fired(self, snooze_id: int, delivered_at: datetime | None = None) -> None:
        await self.conn.execute(
            """UPDATE snoozed_reminders SET fired=1, fire_at_utc=COALESCE(?, fire_at_utc) WHERE id=?""",
            (delivered_at.astimezone(UTC).isoformat() if delivered_at else None, snooze_id),
        )

    async def was_paid(self, sub_id: int, due: date) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM payment_history WHERE subscription_id=? AND paid_for_date=? LIMIT 1",
            (sub_id, due.isoformat()),
        ) as cur:
            return await cur.fetchone() is not None

    async def pay_subscription(self, sub: Subscription, user_id: int) -> Subscription | None:
        next_date = advance_billing_date(sub.next_billing_date, sub.billing_period, sub.anchor_day)
        async with self._transaction() as conn:
            async with conn.execute(
                """UPDATE subscriptions SET next_billing_date=?, is_paused=?, updated_at=?
                   WHERE id=? AND chat_id=? AND next_billing_date=? AND is_paused=0 AND updated_at=?
                   AND NOT EXISTS (SELECT 1 FROM payment_history WHERE subscription_id=subscriptions.id
                                   AND paid_for_date=subscriptions.next_billing_date) RETURNING *""",
                (
                    next_date.isoformat(),
                    int(not sub.is_recurring),
                    _now_iso(),
                    sub.id,
                    sub.chat_id,
                    sub.next_billing_date.isoformat(),
                    sub.updated_at,
                ),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return None
            await conn.execute(
                """INSERT INTO payment_history(subscription_id, chat_id, paid_by_user_id,
                   paid_for_date, amount_minor, currency, paid_at_utc) VALUES (?,?,?,?,?,?,?)""",
                (
                    sub.id,
                    sub.chat_id,
                    user_id,
                    sub.next_billing_date.isoformat(),
                    sub.amount_minor,
                    sub.currency,
                    _now_iso(),
                ),
            )
        return _row_to_sub(row)

    # ── FX Rates ────────────────────────────────────────────────────────

    async def get_fx_rates(self, base: str = "USD") -> FxRatesSnapshot | None:
        async with self.conn.execute(
            "SELECT * FROM fx_rates WHERE base = ?", (base.upper(),)
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            try:
                rates = validated_rates(json.loads(row["rates_json"]), row["base"])
                fetched_at = datetime.fromisoformat(row["fetched_at_utc"])
            except (TypeError, ValueError):
                return None
            if rates is None or fetched_at.tzinfo is None:
                return None
            return FxRatesSnapshot(base=row["base"], rates=rates, fetched_at_utc=fetched_at)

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
