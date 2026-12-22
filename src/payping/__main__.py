from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.fsm.strategy import FSMStrategy
from aiogram.methods import AnswerCallbackQuery, TelegramMethod
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
)

from payping.config import load_settings
from payping.db import Database
from payping.fsm_storage import SQLiteStorage
from payping.handlers import register_routers
from payping.layout import level_buttons
from payping.monitoring import OwnerAlerts, RunMarker
from payping.rates import FxRatesService
from payping.scheduler import ReminderScheduler

logger = logging.getLogger(__name__)


async def setup_commands(bot: Bot) -> None:
    private_cmds = [
        # /start always sends a new screen, /menu updates the one that is already in the chat.
        BotCommand(command="menu", description="Главный экран"),
        BotCommand(command="add", description="Добавить платёж"),
        BotCommand(command="list", description="Все платежи"),
        BotCommand(command="total", description="Расходы"),
        BotCommand(command="settings", description="Напоминания, часовой пояс, валюта"),
        BotCommand(command="help", description="Как пользоваться"),
        BotCommand(command="cancel", description="Отменить ввод"),
    ]
    group_cmds = [
        BotCommand(command="add", description="Добавить общий платёж"),
        BotCommand(command="list", description="Все общие платежи"),
        BotCommand(command="total", description="Общие расходы"),
        BotCommand(command="settings", description="Напоминания, права, валюта"),
        BotCommand(command="help", description="Как пользоваться"),
        BotCommand(command="cancel", description="Отменить ввод"),
    ]
    await bot.set_my_commands(private_cmds, scope=BotCommandScopeAllPrivateChats())
    await bot.set_my_commands(group_cmds, scope=BotCommandScopeAllGroupChats())


async def ignore_late_answers(
    make_request: NextRequestMiddlewareType, bot: Bot, method: TelegramMethod
) -> object:
    """A button pressed while the bot was restarting can no longer be answered.

    What it does has already happened by then, so this is not an error.
    """
    try:
        return await make_request(bot, method)
    except TelegramBadRequest as exc:
        if isinstance(method, AnswerCallbackQuery) and "query is too old" in str(exc).lower():
            return True
        raise


async def main() -> None:
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )

    db = Database(settings.db_path)
    await db.connect()

    bot = Bot(
        token=settings.bot_token,
        # A link in a note must not unfold a preview larger than the screen itself.
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    bot.session.middleware(ignore_late_answers)
    bot.session.middleware(level_buttons)
    fx_service = FxRatesService(db)
    alerts = OwnerAlerts(bot, settings.owner_chat_id)
    run_marker = RunMarker(settings.state_dir / "payping.running")
    scheduler = ReminderScheduler(
        bot=bot,
        db=db,
        interval_seconds=settings.scheduler_interval_seconds,
        fx_service=fx_service,
        bot_name=settings.bot_display_name,
        alerts=alerts,
        heartbeat_path=settings.state_dir / "scheduler.heartbeat",
    )

    dp = Dispatcher(
        storage=SQLiteStorage(db),
        events_isolation=SimpleEventIsolation(),
        fsm_strategy=FSMStrategy.USER_IN_TOPIC,
    )
    dp["db"] = db
    dp["fx_service"] = fx_service
    dp["settings"] = settings
    dp["alerts"] = alerts
    register_routers(dp)

    try:
        me = await bot.get_me()
        logger.info("Starting %s (@%s, id=%s)", settings.bot_display_name, me.username, me.id)
        await setup_commands(bot)
        if run_marker.start() is not None:
            logger.warning("The previous run did not stop cleanly")
            await alerts.send(
                "restart",
                "перезапуск после сбоя",
                "Предыдущий запуск бота завершился аварийно. Подробности: "
                "journalctl -u payping.service",
            )
        scheduler.start()
        allowed = dp.resolve_used_update_types()
        logger.info("Allowed updates: %s", allowed)
        await dp.start_polling(bot, allowed_updates=allowed)
        run_marker.clear()
    finally:
        await scheduler.stop()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
