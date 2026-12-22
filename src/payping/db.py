from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import aiosqlite

from payping.dates import advance_billing_date
from payping.models import (
    FxRatesSnapshot,
    ReminderMessage,
    ReminderState,
    Screen,
    SnoozedReminder,
    Space,
    Subscription,
    validated_rates,
)
from payping.parsing import parse_payment_method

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
    is_archived INTEGER NOT NULL DEFAULT 0,
    manual_payment INTEGER NOT NULL DEFAULT 0,
    archived_was_paused INTEGER NOT NULL DEFAULT 0,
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

CREATE TABLE IF NOT EXISTS screens (
    chat_id INTEGER NOT NULL,
    topic_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    owner_id INTEGER,
    PRIMARY KEY (chat_id, topic_id)
);

CREATE TABLE IF NOT EXISTS reminder_messages (
    chat_id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL,
    sent_at_utc TEXT NOT NULL,
    content TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dialogs (
    storage_key TEXT PRIMARY KEY,
    state TEXT,
    data TEXT,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dialogs_expiry ON dialogs(expires_at);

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
CREATE INDEX IF NOT EXISTS idx_paid_chat_date ON payment_history(chat_id, paid_at_utc);
"""


# Any change that can affect a chat's reminders makes the chat due for the scheduler
# again, so the scheduler only visits chats whose next check time has come.
SCHEDULE_STATEMENTS = (
    """CREATE INDEX IF NOT EXISTS idx_spaces_next_check
       ON spaces(is_active, next_check_utc)""",
    """CREATE TRIGGER IF NOT EXISTS schedule_sub_insert
       AFTER INSERT ON subscriptions
       BEGIN
           UPDATE spaces SET next_check_utc = NULL, check_gen = check_gen + 1
           WHERE chat_id = NEW.chat_id;
       END""",
    """CREATE TRIGGER IF NOT EXISTS schedule_sub_update
       AFTER UPDATE ON subscriptions
       BEGIN
           UPDATE spaces SET next_check_utc = NULL, check_gen = check_gen + 1
           WHERE chat_id IN (OLD.chat_id, NEW.chat_id);
       END""",
    """CREATE TRIGGER IF NOT EXISTS schedule_space_settings
       AFTER UPDATE OF timezone, reminder_hour, reminder_minute, is_active, thread_id, chat_id
       ON spaces
       BEGIN
           UPDATE spaces SET next_check_utc = NULL, check_gen = check_gen + 1
           WHERE chat_id = NEW.chat_id;
       END""",
    """CREATE TRIGGER IF NOT EXISTS schedule_snooze_fired
       AFTER UPDATE OF fired ON snoozed_reminders
       BEGIN
           UPDATE spaces SET next_check_utc = NULL, check_gen = check_gen + 1
           WHERE chat_id = NEW.chat_id;
       END""",
)


# A paid one-off payment is stored as paused, but for the user it is done.
IS_SETTLED = """(
    is_paused = 1 AND billing_period = 'once' AND EXISTS (
        SELECT 1 FROM payment_history h
        WHERE h.subscription_id = subscriptions.id
          AND h.paid_for_date = subscriptions.next_billing_date
    )
) AS is_settled"""
SUB_COLUMNS = f"subscriptions.*, {IS_SETTLED}"

# Columns added after the first release: table, name, definition.
ADDED_COLUMNS = (
    ("subscriptions", "is_archived", "INTEGER NOT NULL DEFAULT 0"),
    ("subscriptions", "manual_payment", "INTEGER NOT NULL DEFAULT 0"),
    ("subscriptions", "archived_was_paused", "INTEGER NOT NULL DEFAULT 0"),
    ("spaces", "next_check_utc", "TEXT"),
    ("spaces", "check_gen", "INTEGER NOT NULL DEFAULT 0"),
    ("spaces", "reminder_mode", "TEXT"),
    ("screens", "anchor_id", "INTEGER"),
    ("screens", "is_static", "INTEGER NOT NULL DEFAULT 0"),
    ("screens", "sent_at_utc", "TEXT"),
    ("screens", "shown_at_utc", "TEXT"),
)


# Raise it when the screens already in the chats have to be redrawn after an update.
SCREENS_VERSION = 1


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _utc_iso(moment: datetime | None) -> str | None:
    return moment.astimezone(UTC).isoformat() if moment else None


def _moment(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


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
        reminder_mode=row["reminder_mode"],
    )


def _row_to_screen(row: aiosqlite.Row) -> Screen:
    return Screen(
        message_id=row["message_id"],
        owner_id=row["owner_id"],
        anchor_id=row["anchor_id"],
        is_static=bool(row["is_static"]),
        sent_at=_moment(row["sent_at_utc"]),
        shown_at=_moment(row["shown_at_utc"]),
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
        is_archived=bool(row["is_archived"]),
        manual_payment=bool(row["manual_payment"]),
        archived_was_paused=bool(row["archived_was_paused"]),
        # "in row" would look through the values, not the column names.
        is_settled="is_settled" in row.keys() and bool(row["is_settled"]),  # noqa: SIM118
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class SubscriptionLimitReached(Exception):
    pass


class Database:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._screen_locks: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()
        self._memory = str(path) == ":memory:"
        self._dsn = f"file:payping-{secrets.token_hex(12)}?mode=memory&cache=shared" if self._memory else str(path)
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._dsn, uri=self._memory, isolation_level=None)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        async with self._transaction() as conn:
            for table, column, definition in ADDED_COLUMNS:
                async with conn.execute(f"PRAGMA table_info({table})") as cursor:
                    columns = {row["name"] for row in await cursor.fetchall()}
                if column not in columns:
                    await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            # Earlier releases kept the person's name as the title of their private chat.
            await conn.execute(
                "UPDATE spaces SET title = '' WHERE chat_type = 'private' AND title != ''"
            )
            for statement in SCHEDULE_STATEMENTS:
                await conn.execute(statement)
            async with conn.execute("PRAGMA user_version") as cursor:
                (version,) = await cursor.fetchone()
            if version < SCREENS_VERSION:
                # Have the scheduler renew the screens left by the previous release.
                await conn.execute("UPDATE screens SET shown_at_utc = NULL")
                await conn.execute(
                    "UPDATE spaces SET next_check_utc = NULL, check_gen = check_gen + 1"
                )
                await conn.execute(f"PRAGMA user_version = {SCREENS_VERSION}")
            await conn.execute("""
                CREATE TRIGGER IF NOT EXISTS clear_archived_snoozes
                AFTER UPDATE OF is_archived ON subscriptions WHEN NEW.is_archived = 1
                BEGIN
                    DELETE FROM snoozed_reminders WHERE subscription_id = NEW.id;
                END
            """)

    def screen_lock(self, chat_id: int, topic_id: int) -> asyncio.Lock:
        key = (chat_id, topic_id)
        lock = self._screen_locks.get(key)
        if lock is None:
            lock = self._screen_locks[key] = asyncio.Lock()
        return lock

    async def get_screen(self, chat_id: int, topic_id: int) -> Screen | None:
        async with self.conn.execute(
            "SELECT * FROM screens WHERE chat_id=? AND topic_id=?", (chat_id, topic_id)
        ) as cursor:
            row = await cursor.fetchone()
            return _row_to_screen(row) if row else None

    async def list_screens(self, chat_id: int) -> list[tuple[int, Screen]]:
        async with self.conn.execute(
            "SELECT * FROM screens WHERE chat_id=? ORDER BY topic_id", (chat_id,)
        ) as cursor:
            return [(row["topic_id"], _row_to_screen(row)) for row in await cursor.fetchall()]

    async def save_screen(self, chat_id: int, topic_id: int, screen: Screen) -> None:
        await self.conn.execute(
            """INSERT OR REPLACE INTO screens
               (chat_id, topic_id, message_id, owner_id, anchor_id, is_static,
                sent_at_utc, shown_at_utc)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                chat_id,
                topic_id,
                screen.message_id,
                screen.owner_id,
                screen.anchor_id,
                int(screen.is_static),
                _utc_iso(screen.sent_at),
                _utc_iso(screen.shown_at),
            ),
        )

    async def outdate_screens(self, chat_id: int, idle_since: datetime) -> None:
        """Have the scheduler renew the screens nobody has used since ``idle_since``."""
        async with self._transaction() as conn:
            await conn.execute(
                """UPDATE screens SET shown_at_utc = NULL
                   WHERE chat_id = ? AND is_static = 0 AND shown_at_utc <= ?""",
                (chat_id, _utc_iso(idle_since)),
            )
            await conn.execute(
                """UPDATE spaces SET next_check_utc = NULL, check_gen = check_gen + 1
                   WHERE chat_id = ?""",
                (chat_id,),
            )

    async def forget_screen(self, chat_id: int, topic_id: int, message_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM screens WHERE chat_id=? AND topic_id=? AND message_id=?",
            (chat_id, topic_id, message_id),
        )

    async def get_reminder_message(self, chat_id: int) -> ReminderMessage | None:
        async with self.conn.execute(
            "SELECT * FROM reminder_messages WHERE chat_id=?", (chat_id,)
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return ReminderMessage(
            chat_id=row["chat_id"],
            message_id=row["message_id"],
            sent_at=datetime.fromisoformat(row["sent_at_utc"]),
            content=row["content"],
        )

    async def save_reminder_message(self, reminder: ReminderMessage) -> None:
        await self.conn.execute(
            """INSERT OR REPLACE INTO reminder_messages
               (chat_id, message_id, sent_at_utc, content) VALUES (?,?,?,?)""",
            (
                reminder.chat_id,
                reminder.message_id,
                _utc_iso(reminder.sent_at),
                reminder.content,
            ),
        )

    async def forget_reminder_message(self, chat_id: int, message_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM reminder_messages WHERE chat_id=? AND message_id=?", (chat_id, message_id)
        )

    async def open_form_until(self, chat_id: int, now: datetime) -> datetime | None:
        """When an unfinished form in the chat expires; until then the screen must keep it."""
        async with self.conn.execute(
            """SELECT MAX(expires_at) FROM dialogs
               WHERE state IS NOT NULL AND expires_at > ?
                 AND NOT COALESCE(json_extract(data, '$.optional'), 0)
                 AND json_extract(storage_key, '$.chat_id') = ?""",
            (int(now.timestamp()), chat_id),
        ) as cursor:
            (expires_at,) = await cursor.fetchone()
        return datetime.fromtimestamp(expires_at, UTC) if expires_at else None

    async def forget_optional_questions(self, chat_id: int) -> None:
        """Called when another screen replaces a question that needed no answer."""
        await self.conn.execute(
            """DELETE FROM dialogs WHERE json_extract(data, '$.optional')
               AND json_extract(storage_key, '$.chat_id') = ?""",
            (chat_id,),
        )

    async def prune_dialogs(self, now: int) -> None:
        await self.conn.execute("DELETE FROM dialogs WHERE expires_at<=?", (now,))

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

    async def list_due_spaces(self, now_utc: datetime) -> list[tuple[Space, int]]:
        """Active chats whose next scheduler check has come, with their change counter."""
        now = now_utc.astimezone(UTC).isoformat()
        async with self.conn.execute(
            """SELECT * FROM spaces
               WHERE is_active = 1 AND (
                   next_check_utc IS NULL OR next_check_utc <= ?
                   OR EXISTS (SELECT 1 FROM snoozed_reminders z
                              WHERE z.chat_id = spaces.chat_id AND z.fired = 0
                                AND z.fire_at_utc <= ?)
               )
               ORDER BY next_check_utc IS NOT NULL, next_check_utc""",
            (now, now),
        ) as cur:
            return [(_row_to_space(r), int(r["check_gen"])) for r in await cur.fetchall()]

    async def set_next_check(self, chat_id: int, next_check_utc: datetime, expected_gen: int) -> bool:
        """Park a chat until ``next_check_utc`` unless something changed it meanwhile."""
        cur = await self.conn.execute(
            "UPDATE spaces SET next_check_utc = ? WHERE chat_id = ? AND check_gen = ?",
            (next_check_utc.astimezone(UTC).isoformat(), chat_id, expected_gen),
        )
        return cur.rowcount > 0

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
            "reminder_mode",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return await self.get_space(chat_id)
        updates["updated_at"] = _now_iso()
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [chat_id]
        await self.conn.execute(f"UPDATE spaces SET {cols} WHERE chat_id = ?", params)
        return await self.get_space(chat_id)

    async def turn_reminders_off(self, chat_id: int) -> Space | None:
        async with self._transaction() as conn:
            await conn.execute(
                """UPDATE spaces SET reminder_mode = 'off', updated_at = ?,
                       next_check_utc = NULL, check_gen = check_gen + 1
                   WHERE chat_id = ?""",
                (_now_iso(), chat_id),
            )
            # Nothing is going to be repeated either.
            await conn.execute(
                "DELETE FROM snoozed_reminders WHERE chat_id = ? AND fired = 0", (chat_id,)
            )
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
            # Message ids of the old group are meaningless after migration.
            for table in ("screens", "reminder_messages"):
                await conn.execute(f"DELETE FROM {table} WHERE chat_id=?", (old_chat_id,))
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

    # ── Personal data ───────────────────────────────────────────────────

    async def personal_data_summary(self, user_id: int) -> tuple[int, int]:
        """(payments in the user's private chat, group payments they added)."""
        async with self.conn.execute(
            """SELECT
                 (SELECT COUNT(*) FROM subscriptions WHERE chat_id = ?),
                 (SELECT COUNT(*) FROM subscriptions WHERE created_by_user_id = ? AND chat_id != ?)""",
            (user_id, user_id, user_id),
        ) as cur:
            row = await cur.fetchone()
            return (int(row[0]), int(row[1])) if row else (0, 0)

    async def erase_user_data(self, user_id: int) -> None:
        """Delete the user's private chat with everything in it and unlink them from groups.

        Group payments belong to the other members too, so they stay, but without the
        user's name or id.
        """
        async with self._transaction() as conn:
            # Subscriptions, reminders, snoozes and payment history go with the chat.
            for table in ("spaces", "snoozed_reminders", "screens", "reminder_messages"):
                await conn.execute(f"DELETE FROM {table} WHERE chat_id = ?", (user_id,))
            await conn.execute(
                "UPDATE screens SET owner_id = NULL WHERE owner_id = ?", (user_id,)
            )
            await conn.execute(
                """DELETE FROM dialogs
                   WHERE json_extract(storage_key, '$.user_id') = ?
                      OR json_extract(storage_key, '$.chat_id') = ?""",
                (user_id, user_id),
            )
            await conn.execute(
                """UPDATE subscriptions SET created_by_user_id = 0, created_by_name = ''
                   WHERE created_by_user_id = ?""",
                (user_id,),
            )
            await conn.execute(
                "UPDATE payment_history SET paid_by_user_id = 0 WHERE paid_by_user_id = ?",
                (user_id,),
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
        max_subscriptions: int | None = None,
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
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?
            WHERE ? IS NULL OR (SELECT COUNT(*) FROM subscriptions WHERE chat_id=?) < ?
            RETURNING *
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
                max_subscriptions,
                chat_id,
                max_subscriptions,
            ),
        ) as cur:
            row = await cur.fetchone()
            if row is None:
                raise SubscriptionLimitReached
            return _row_to_sub(row)

    async def get_subscription(self, sub_id: int) -> Subscription | None:
        async with self.conn.execute(
            f"SELECT {SUB_COLUMNS} FROM subscriptions WHERE id = ?", (sub_id,)
        ) as cur:
            row = await cur.fetchone()
            return _row_to_sub(row) if row else None

    async def list_subscriptions(self, chat_id: int, *, archived: bool = False) -> list[Subscription]:
        async with self.conn.execute(
            f"""
            SELECT {SUB_COLUMNS} FROM subscriptions
            WHERE chat_id = ? AND is_archived = ?
            ORDER BY is_paused ASC, next_billing_date ASC, id ASC
            """,
            (chat_id, int(archived)),
        ) as cur:
            rows = await cur.fetchall()
            return [_row_to_sub(r) for r in rows]

    async def count_archived_subscriptions(self, chat_id: int) -> int:
        async with self.conn.execute(
            "SELECT COUNT(*) FROM subscriptions WHERE chat_id = ? AND is_archived = 1",
            (chat_id,),
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else 0

    async def payment_method_rows(
        self, chat_id: int, *, conn: aiosqlite.Connection | None = None
    ) -> list[tuple[int, str]]:
        async with (conn or self.conn).execute(
            "SELECT id, payment_method FROM subscriptions "
            "WHERE chat_id = ? AND payment_method != '' ORDER BY id",
            (chat_id,),
        ) as cur:
            return [(row["id"], row["payment_method"]) for row in await cur.fetchall()]

    async def replace_payment_method(
        self, chat_id: int, label: str, expected: list[tuple[int, str]], replacement: str = ""
    ) -> bool:
        async with self._transaction() as conn:
            current = [
                (sub_id, raw)
                for sub_id, raw in await self.payment_method_rows(chat_id, conn=conn)
                if (method := parse_payment_method(raw)) and method.casefold() == label.casefold()
            ]
            if not current or current != expected:
                return False
            now = _now_iso()
            await conn.executemany(
                "UPDATE subscriptions SET payment_method = ?, updated_at = ? "
                "WHERE chat_id = ? AND id = ?",
                [(replacement, now, chat_id, sub_id) for sub_id, _ in current],
            )
            return True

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
            "is_archived",
            "manual_payment",
            "archived_was_paused",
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
            elif k in {"is_paused", "is_archived", "manual_payment", "archived_was_paused"} and isinstance(v, bool):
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
            f"UPDATE subscriptions SET {cols} WHERE {condition} RETURNING *, {IS_SETTLED}", params
        ) as cur:
            row = await cur.fetchone()
            return _row_to_sub(row) if row else None

    async def delete_subscription(self, sub_id: int, chat_id: int, *, archived_only: bool = False) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM subscriptions WHERE id = ? AND chat_id = ? AND (NOT ? OR is_archived=1)",
            (sub_id, chat_id, archived_only),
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
                   WHERE id=? AND chat_id=? AND is_paused=0 AND is_archived=0""",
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

    async def reminder_state(self, chat_id: int) -> ReminderState:
        """What the chat was already told about its payments, and what it asked to repeat."""
        state = ReminderState()
        async with self.conn.execute(
            """SELECT r.subscription_id, r.billing_date, r.days_before, r.kind
               FROM subscriptions s JOIN sent_reminders r ON r.subscription_id=s.id
                AND r.billing_date IN (s.next_billing_date, s.promo_end_date)
               WHERE s.chat_id=?""",
            (chat_id,),
        ) as cur:
            state.sent = {tuple(row) for row in await cur.fetchall()}
        async with self.conn.execute(
            """SELECT subscription_id, fire_at_utc FROM snoozed_reminders
               WHERE chat_id=? AND fired=0""",
            (chat_id,),
        ) as cur:
            state.snoozed = {
                row["subscription_id"]: datetime.fromisoformat(row["fire_at_utc"])
                for row in await cur.fetchall()
            }
        return state

    async def list_due_snoozes(
        self, now_utc: datetime, chat_id: int | None = None
    ) -> list[SnoozedReminder]:
        """Repeats whose time has come, in one chat or in all of them."""
        async with self.conn.execute(
            """
            SELECT * FROM snoozed_reminders
            WHERE fired = 0 AND fire_at_utc <= ? AND (? IS NULL OR chat_id = ?)
            ORDER BY fire_at_utc ASC, id ASC
            """,
            (now_utc.astimezone(UTC).isoformat(), chat_id, chat_id),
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

    async def drop_snoozes_of_inactive_chats(self, now_utc: datetime) -> None:
        """A chat that blocked the bot must not get an old repeat when it comes back."""
        await self.conn.execute(
            """UPDATE snoozed_reminders SET fired = 1
               WHERE fired = 0 AND fire_at_utc <= ?
                 AND chat_id IN (SELECT chat_id FROM spaces WHERE is_active = 0)""",
            (now_utc.astimezone(UTC).isoformat(),),
        )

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

    async def paid_date(self, sub_id: int, paid_at: str) -> date | None:
        """The date covered by the payment marked at ``paid_at``, unless the mark was removed."""
        async with self.conn.execute(
            "SELECT paid_for_date FROM payment_history WHERE subscription_id=? AND paid_at_utc=?",
            (sub_id, paid_at),
        ) as cur:
            row = await cur.fetchone()
        return date.fromisoformat(row[0]) if row else None

    async def pay_subscription(self, sub: Subscription, user_id: int) -> Subscription | None:
        next_date = advance_billing_date(sub.next_billing_date, sub.billing_period, sub.anchor_day)
        paid_at = _now_iso()
        async with self._transaction() as conn:
            async with conn.execute(
                """UPDATE subscriptions SET next_billing_date=?, is_paused=?, updated_at=?
                   WHERE id=? AND chat_id=? AND next_billing_date=? AND is_paused=0 AND is_archived=0 AND updated_at=?
                   AND NOT EXISTS (SELECT 1 FROM payment_history WHERE subscription_id=subscriptions.id
                                   AND paid_for_date=subscriptions.next_billing_date) RETURNING *""",
                (
                    next_date.isoformat(),
                    int(not sub.is_recurring),
                    paid_at,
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
                    sub.amount_on(sub.next_billing_date),
                    sub.currency,
                    paid_at,
                ),
            )
        paid = _row_to_sub(row)
        paid.is_settled = not paid.is_recurring
        return paid

    async def undo_payment(
        self, sub_id: int, chat_id: int, user_id: int, paid_at: str
    ) -> Subscription | None:
        async with self._transaction() as conn:
            async with conn.execute(
                """SELECT id, paid_for_date FROM payment_history
                   WHERE subscription_id=? AND chat_id=? AND paid_by_user_id=? AND paid_at_utc=?""",
                (sub_id, chat_id, user_id, paid_at),
            ) as cursor:
                payment = await cursor.fetchone()
            if payment is None:
                return None
            async with conn.execute(
                """UPDATE subscriptions SET next_billing_date=?, is_paused=0, updated_at=?
                   WHERE id=? AND chat_id=? AND is_archived=0 AND updated_at=? RETURNING *""",
                (payment["paid_for_date"], _now_iso(), sub_id, chat_id, paid_at),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            await conn.execute("DELETE FROM payment_history WHERE id=?", (payment["id"],))
            return _row_to_sub(row)

    async def recent_payments(self, sub_id: int, chat_id: int) -> list[tuple[date, int, str]]:
        async with self.conn.execute(
            """SELECT paid_for_date, amount_minor, currency FROM payment_history
               WHERE subscription_id=? AND chat_id=? ORDER BY id DESC LIMIT 10""",
            (sub_id, chat_id),
        ) as cursor:
            return [(date.fromisoformat(row[0]), row[1], row[2]) for row in await cursor.fetchall()]

    async def payment_history_summary(self, sub_id: int, chat_id: int) -> tuple[int, dict[str, int]]:
        async with self.conn.execute(
            """SELECT currency, COUNT(*) AS cnt, SUM(amount_minor) AS total
               FROM payment_history WHERE subscription_id=? AND chat_id=? GROUP BY currency""",
            (sub_id, chat_id),
        ) as cursor:
            rows = await cursor.fetchall()
            count = sum(int(row["cnt"]) for row in rows)
            totals = {row["currency"]: int(row["total"]) for row in rows}
            return count, totals

    async def paid_amounts(self, chat_id: int, start: datetime, end: datetime) -> dict[str, int]:
        async with self.conn.execute(
            """SELECT currency, SUM(amount_minor) AS total FROM payment_history
               WHERE chat_id=? AND paid_at_utc>=? AND paid_at_utc<? GROUP BY currency""",
            (chat_id, start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat()),
        ) as cursor:
            return {row["currency"]: row["total"] for row in await cursor.fetchall()}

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
