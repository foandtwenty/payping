from pathlib import Path

import aiohttp
import pytest
from aiogram import Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.fsm.strategy import FSMStrategy

from payping.db import Database
from payping.handlers import register_routers


@pytest.fixture(autouse=True)
def no_live_rates(monkeypatch):
    """Exchange rates never come from the network in tests."""

    def offline(**kwargs):
        raise aiohttp.ClientError("offline")

    monkeypatch.setattr("payping.rates.aiohttp.ClientSession", offline)


@pytest.fixture(scope="session")
def dispatcher():
    dp = Dispatcher(fsm_strategy=FSMStrategy.USER_IN_TOPIC, events_isolation=SimpleEventIsolation())
    register_routers(dp)
    return dp


@pytest.fixture
async def db(tmp_path: Path):
    db = Database(tmp_path / "payments.sqlite")
    await db.connect()
    try:
        yield db
    finally:
        await db.close()
