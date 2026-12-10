from __future__ import annotations

import logging

from aiogram import Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import StateFilter
from aiogram.types import CallbackQuery, ErrorEvent, Message

from payping.db import Database
from payping.handlers import add_flow, common, settings, subscriptions, totals
from payping.handlers.guards import STALE, guard_callback, guard_message
from payping.handlers.helpers import render_panel
from payping.monitoring import OwnerAlerts

logger = logging.getLogger(__name__)
ERROR_TEXT = "Что-то пошло не так. Попробуй ещё раз или открой /start."


async def on_error(event: ErrorEvent, alerts: OwnerAlerts | None = None) -> bool:
    """Log unexpected failures and never leave a button spinning without an answer."""
    logger.exception("Unhandled error in update %s", event.update.update_id, exc_info=event.exception)
    if alerts is not None:
        await alerts.error("обработка сообщения", event.exception)
    call = event.update.callback_query
    message = event.update.message
    try:
        if call is not None:
            await call.answer(ERROR_TEXT, show_alert=True)
        elif message is not None and message.chat.type == "private":
            await message.answer(ERROR_TEXT)
    except TelegramAPIError:
        logger.warning("Could not report the error to the user")
    return True


def register_routers(dp: Dispatcher) -> None:
    dp.errors.register(on_error)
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
            "Выбери вариант кнопкой или ответь текстом на вопрос выше. Передумал — /cancel.",
        )

    dp.include_router(fallback)
