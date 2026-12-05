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
