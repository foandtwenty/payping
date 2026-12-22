from __future__ import annotations

import logging

from aiogram import Dispatcher, F, Router
from aiogram.enums import ContentType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ErrorEvent, Message

from payping.config import Settings
from payping.db import Database
from payping.handlers import add_flow, common, settings, subscriptions, totals
from payping.handlers.guards import STALE, guard_callback, guard_message
from payping.handlers.helpers import ONLY_TEXT, ask_again, show_home, try_delete_user_message
from payping.monitoring import OwnerAlerts
from payping.rates import FxRatesService

logger = logging.getLogger(__name__)
ERROR_TEXT = "Что-то пошло не так. Попробуй ещё раз или отправь /start."
UNKNOWN_COMMAND = "<b>Не знаю такой команды.</b>"

# What people send themselves; service messages like a pinned one need no answer.
USER_CONTENT = {
    ContentType.TEXT,
    ContentType.PHOTO,
    ContentType.DOCUMENT,
    ContentType.STICKER,
    ContentType.VOICE,
    ContentType.AUDIO,
    ContentType.VIDEO,
    ContentType.VIDEO_NOTE,
    ContentType.ANIMATION,
    ContentType.CONTACT,
    ContentType.LOCATION,
    ContentType.POLL,
    ContentType.DICE,
}


async def on_error(event: ErrorEvent, alerts: OwnerAlerts | None = None) -> bool:
    """Log unexpected failures and never leave a button spinning without an answer."""
    logger.exception("Unhandled error in update %s", event.update.update_id, exc_info=event.exception)
    if alerts is not None:
        await alerts.error("при обработке сообщения", event.exception)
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
    dp.include_router(subscriptions.router)
    dp.include_router(totals.router)
    dp.include_router(settings.router)
    # Takes any other text of a private chat as a new payment, so it goes last.
    dp.include_router(add_flow.router)
    fallback = Router(name="stale_buttons")

    @fallback.callback_query()
    async def stale_button(call: CallbackQuery) -> None:
        await call.answer(STALE, show_alert=True)

    @fallback.message(
        StateFilter(subscriptions.EditSubStates, settings.SettingsStates),
        ~F.text.startswith("/") | ~F.text,
    )
    async def not_an_answer(message: Message, state: FSMContext, db: Database) -> None:
        await ask_again(db, message, state, notice=ONLY_TEXT)

    @fallback.message(F.chat.type == "private", F.content_type.in_(USER_CONTENT))
    async def unexpected_message(
        message: Message,
        state: FSMContext,
        db: Database,
        settings: Settings,
        fx_service: FxRatesService,
        raw_state: str | None = None,
    ) -> None:
        """An unknown command or a sticker: answer it on the current screen."""
        if raw_state == add_flow.AddSubStates.card.state:
            await add_flow.repeat_card(db, message, state, UNKNOWN_COMMAND)
        elif raw_state:
            await ask_again(db, message, state, notice=UNKNOWN_COMMAND)
        else:
            notice = UNKNOWN_COMMAND if message.text else "<b>Понимаю текст и скриншоты подписок.</b>"
            await show_home(
                db, message, settings.bot_display_name, fx_service, notice=f"{notice}\n\n"
            )
            await try_delete_user_message(message)

    dp.include_router(fallback)
