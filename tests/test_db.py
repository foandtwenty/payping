from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from payping.db import Database
from payping.models import BillingPeriod, FxRatesSnapshot


@pytest.mark.asyncio
async def test_space_crud_and_isolation(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:
        dm = await db.ensure_space(1001, "private", "Kirill")
        grp = await db.ensure_space(-5001, "group", "Family")
        assert dm.invite_token != grp.invite_token
        assert (await db.get_space_by_token(grp.invite_token)) is not None

        s1 = await db.create_subscription(
            chat_id=dm.chat_id,
            created_by_user_id=1001,
            created_by_name="Kirill",
            name="Claude",
            amount_minor=2000,
            currency="USD",
            billing_period=BillingPeriod.MONTHLY,
            next_billing_date=date(2026, 12, 23),
            anchor_day=23,
            remind_days=[2, 0],
            payment_method="Card B",
        )
        s2 = await db.create_subscription(
            chat_id=grp.chat_id,
            created_by_user_id=1001,
            created_by_name="Kirill",
            name="Spotify Duo",
            amount_minor=749,
            currency="USD",
            billing_period=BillingPeriod.MONTHLY,
            next_billing_date=date(2026, 12, 18),
            anchor_day=18,
            remind_days=[2, 0],
            payment_method="Card A",
        )

        assert [s.id for s in await db.list_subscriptions(dm.chat_id)] == [s1.id]
        assert [s.id for s in await db.list_subscriptions(grp.chat_id)] == [s2.id]

        # Cannot delete another chat's subscription
        assert await db.delete_subscription(s2.id, dm.chat_id) is False
        assert await db.delete_subscription(s1.id, dm.chat_id) is True
        assert await db.list_subscriptions(dm.chat_id) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_group_migration_preserves_subscriptions(tmp_path: Path) -> None:
    db = Database(tmp_path / "mig.db")
    await db.connect()
    try:
        await db.ensure_space(-200, "group", "Family")
        sub = await db.create_subscription(
            chat_id=-200,
            created_by_user_id=1,
            created_by_name="Kirill",
            name="iCloud",
            amount_minor=299,
            currency="USD",
            billing_period=BillingPeriod.MONTHLY,
            next_billing_date=date(2026, 12, 20),
            anchor_day=20,
            remind_days=[2, 0],
        )
        await db.migrate_chat(-200, -1001234567890)
        assert await db.get_space(-200) is None
        migrated_space = await db.get_space(-1001234567890)
        assert migrated_space is not None
        assert migrated_space.chat_type == "supergroup"
        subs = await db.list_subscriptions(-1001234567890)
        assert len(subs) == 1
        assert subs[0].id == sub.id
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_fx_rates_roundtrip(tmp_path: Path) -> None:
    db = Database(tmp_path / "fx.db")
    await db.connect()
    try:
        snap = FxRatesSnapshot(
            base="USD",
            rates={"USD": 1.0, "RUB": 95.5, "KZT": 500.0},
            fetched_at_utc=datetime(2026, 12, 5, 9, 0, tzinfo=UTC),
        )
        await db.save_fx_rates(snap)
        loaded = await db.get_fx_rates("USD")
        assert loaded is not None
        assert loaded.rates["RUB"] == 95.5
    finally:
        await db.close()


async def test_payment_is_atomic_and_cancels_pending_snooze(db):
    import asyncio
    import sqlite3

    space = await db.ensure_space(-1, "group")
    sub = await db.create_subscription(
        chat_id=space.chat_id,
        created_by_user_id=1,
        created_by_name="А",
        name="Дом",
        currency="RUB",
        amount_minor=100,
        billing_period="monthly",
        next_billing_date=date(2028, 1, 31),
        anchor_day=31,
        remind_days=[0],
    )
    now = datetime.now(UTC)
    assert await db.add_snooze(sub.id, 123, now) is None
    await db.add_snooze(sub.id, space.chat_id, now)
    await db.add_snooze(sub.id, space.chat_id, now)
    assert len(await db.list_due_snoozes(now)) == 1
    sub = await db.get_subscription(sub.id)
    await db.conn.execute("""
        CREATE TRIGGER fail_payment BEFORE INSERT ON payment_history
        BEGIN SELECT RAISE(ABORT, 'test rollback'); END
    """)
    with pytest.raises(sqlite3.IntegrityError):
        await db.pay_subscription(sub, 1)
    assert await db.get_subscription(sub.id) == sub
    assert len(await db.list_due_snoozes(now)) == 1
    await db.conn.execute("DROP TRIGGER fail_payment")
    results = await asyncio.gather(db.pay_subscription(sub, 1), db.pay_subscription(sub, 2))
    assert sum(result is not None for result in results) == 1
    assert (await db.get_subscription(sub.id)).next_billing_date == date(2028, 2, 29)
    assert await db.list_due_snoozes(now) == []
    async with db.conn.execute("SELECT COUNT(*) FROM payment_history") as cur:
        assert (await cur.fetchone())[0] == 1


async def test_concurrent_space_creation_and_migration_into_existing_group(db):
    import asyncio

    spaces = await asyncio.gather(*(db.ensure_space(-42, "group", "Дом") for _ in range(8)))
    assert len({space.invite_token for space in spaces}) == 1
    await db.update_space(-42, group_edit_policy="admins", timezone="UTC", base_currency="USD")
    await db.ensure_space(-88, "supergroup", "Новый дом")
    for chat_id in (-42, -88):
        sub = await db.create_subscription(
            chat_id=chat_id,
            created_by_user_id=1,
            created_by_name="А",
            name="Дом",
            currency="RUB",
            amount_minor=100,
            billing_period="monthly",
            next_billing_date=date(2028, 1, 31),
            anchor_day=31,
            remind_days=[0],
        )
        await db.pay_subscription(sub, 1)
        await db.add_snooze(sub.id, chat_id, datetime.now(UTC))
    await asyncio.gather(db.migrate_chat(-42, -88), db.migrate_chat(-42, -88))
    assert await db.get_space(-42) is None
    dest = await db.get_space_by_token(spaces[0].invite_token)
    assert (dest.chat_id, dest.group_edit_policy, dest.timezone, dest.base_currency) == (
        -88,
        "admins",
        "UTC",
        "USD",
    )
    assert len(await db.list_subscriptions(-88)) == 2
    for table in ("payment_history", "snoozed_reminders"):
        async with db.conn.execute(f"SELECT chat_id FROM {table}") as cur:
            assert [row[0] for row in await cur.fetchall()] == [-88, -88]
    async with db.conn.execute("PRAGMA foreign_key_check") as cur:
        assert not await cur.fetchall()


async def test_in_memory_database_transactions_and_worker_lock():
    db = Database(Path(":memory:"))
    await db.connect()
    try:
        await db.ensure_space(-1, "group")
        await db.migrate_chat(-1, -2)
        assert await db.get_space(-2) is not None
        async with db.scheduler_slot() as first, db.scheduler_slot() as second:
            assert first and not second
    finally:
        await db.close()


async def test_existing_database_migrates_and_keeps_old_payment(tmp_path):
    import sqlite3

    from payping.db import SCHEMA_SQL

    path = tmp_path / "old.sqlite"
    schema = "\n".join(
        line
        for line in SCHEMA_SQL.splitlines()
        if not any(
            f"    {column} INTEGER" in line
            for column in ("is_archived", "manual_payment", "archived_was_paused")
        )
    )
    with sqlite3.connect(path) as old:
        old.executescript(schema)
        old.execute("""
            INSERT INTO spaces(chat_id,chat_type,invite_token,created_at,updated_at)
            VALUES (1,'private','test','2026-01-01','2026-01-01')
        """)
        old.execute("""
            INSERT INTO subscriptions(chat_id,created_by_user_id,name,amount_minor,
                                      next_billing_date,anchor_day,created_at,updated_at)
            VALUES (1,1,'Дом',100,'2026-12-01',1,'2026-01-01','2026-01-01')
        """)
    db = Database(path)
    await db.connect()
    try:
        (sub,) = await db.list_subscriptions(1)
        assert sub.name == "Дом"
        assert not sub.is_archived and not sub.manual_payment
    finally:
        await db.close()


async def test_dialog_storage_survives_reopen_and_prunes_expiry(tmp_path, monkeypatch):
    from aiogram.fsm.storage.base import StorageKey

    from payping.fsm_storage import DRAFT_TTL, SQLiteStorage

    clock = [100]
    monkeypatch.setattr("payping.fsm_storage.time", lambda: clock[0])
    path = tmp_path / "drafts.sqlite"
    key = StorageKey(bot_id=10, chat_id=-5, user_id=1, thread_id=2)
    other_thread = StorageKey(bot_id=10, chat_id=-5, user_id=1, thread_id=9)
    first = Database(path)
    await first.connect()
    storage = SQLiteStorage(first)
    await storage.set_state(key, "AddSubStates:card")
    await storage.set_data(key, {"name": "VPN", "panel_id": 42})
    await first.close()

    second = Database(path)
    await second.connect()
    try:
        restored = SQLiteStorage(second)
        assert await restored.get_state(key) == "AddSubStates:card"
        assert await restored.get_data(key) == {"name": "VPN", "panel_id": 42}
        assert await restored.get_data(other_thread) == {}
        clock[0] += DRAFT_TTL
        assert await restored.get_state(key) is None
        await second.prune_dialogs(clock[0])
        async with second.conn.execute("SELECT COUNT(*) FROM dialogs") as cursor:
            assert (await cursor.fetchone())[0] == 0
    finally:
        await second.close()


async def test_subscription_limit_is_atomic_across_two_writers(db):
    import asyncio

    from payping.db import SubscriptionLimitReached

    await db.ensure_space(15, "private")

    async def create(name):
        return await db.create_subscription(
            chat_id=15,
            created_by_user_id=15,
            created_by_name="А",
            name=name,
            amount_minor=100,
            currency="RUB",
            billing_period="monthly",
            next_billing_date=date(2027, 1, 1),
            anchor_day=1,
            remind_days=[0],
            max_subscriptions=1,
        )

    results = await asyncio.gather(create("Первый"), create("Второй"), return_exceptions=True)
    assert sum(isinstance(result, SubscriptionLimitReached) for result in results) == 1
    assert len(await db.list_subscriptions(15)) == 1
