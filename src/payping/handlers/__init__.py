from __future__ import annotations

from aiogram import Dispatcher, F, Router
from aiogram.filters import StateFilter
from aiogram.types import CallbackQuery, Message

from payping.db import Database
from payping.handlers import add_flow, common, settings, subscriptions, totals
from payping.handlers.guards import STALE, guard_callback, guard_message
from payping.handlers.helpers import render_panel


def register_routers(dp: Dispatcher) -> None:
    dp.callback_query.outer_middleware(guard_callback)
    dp.message.middleware(guard_message)
    dp.include_router(common.router)
    dp.include_router(add_flow.router)
    dp.include_router(subscriptions.router)
    dp.include_router(totals.router)
    dp.include_router(settings.router)
    fallback = Router(name="stale_buttons")

    @fallback.callback_query()
    async def stale_button(call: CallbackQuery) -> None:
        await call.answer(STALE, show_alert=True)

    @fallback.message(
        StateFilter(add_flow.AddSubStates, subscriptions.EditSubStates, settings.SettingsStates),
        ~F.text.startswith("/") | ~F.text,
    )
    async def step_hint(message: Message, db: Database) -> None:
        await render_panel(
            db,
            message,
            None,
            "Продолжи с кнопки или отправь текст в ответ на вопрос. Для отмены — /cancel.",
        )

    dp.include_router(fallback)
