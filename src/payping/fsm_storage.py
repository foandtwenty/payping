from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict
from time import time
from typing import Any, Literal

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey

from payping.db import Database

DRAFT_TTL = 24 * 60 * 60


class SQLiteStorage(BaseStorage):
    """Persist Telegram dialogs across releases using the existing database connection."""

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _key(key: StorageKey) -> str:
        return json.dumps(asdict(key), sort_keys=True, separators=(",", ":"))

    async def _set(
        self, key: StorageKey, part: Literal["state", "data"], value: str | None
    ) -> None:
        now = int(time())
        await self.db.conn.execute(
            f"""INSERT INTO dialogs(storage_key, {part}, expires_at) VALUES (?, ?, ?)
                ON CONFLICT(storage_key) DO UPDATE SET
                    {part}=excluded.{part}, expires_at=excluded.expires_at""",
            (self._key(key), value, now + DRAFT_TTL),
        )
        if value is None:
            await self.db.conn.execute(
                "DELETE FROM dialogs WHERE storage_key=? AND state IS NULL AND data IS NULL",
                (self._key(key),),
            )

    async def _get(self, key: StorageKey, part: Literal["state", "data"]) -> str | None:
        async with self.db.conn.execute(
            f"SELECT {part} FROM dialogs WHERE storage_key=? AND expires_at>?",
            (self._key(key), int(time())),
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        # Purge the expired payload first so a new dialog cannot pick up old fields.
        await self.db.prune_dialogs(int(time()))
        await self._set(key, "state", state.state if isinstance(state, State) else state)

    async def get_state(self, key: StorageKey) -> str | None:
        return await self._get(key, "state")

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        await self._set(key, "data", json.dumps(dict(data)) if data else None)

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        value = await self._get(key, "data")
        return json.loads(value) if value is not None else {}

    async def close(self) -> None:
        # The application owns the shared database connection.
        return None
