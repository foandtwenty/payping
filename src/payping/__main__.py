from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.fsm.strategy import FSMStrategy
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
)

from payping.config import load_settings
from payping.db import Database
from payping.fsm_storage import SQLiteStorage
from payping.handlers import register_routers
from payping.monitoring import OwnerAlerts, RunMarker
from payping.rates import FxRatesService
from payping.scheduler import ReminderScheduler

logger = logging.getLogger(__name__)


async def setup_commands(bot: Bot) -> None:
    private_cmds = [
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="add", description="Добавить подписку или платёж"),
        BotCommand(command="list", description="Список платежей"),
        BotCommand(command="total", description="Подсчёт общих расходов"),
        BotCommand(command="settings", description="Часовой пояс, время и валюта"),
        BotCommand(command="help", description="Справка и быстрый ввод"),
        BotCommand(command="cancel", description="Отменить текущий шаг"),
    ]
    group_cmds = [
        BotCommand(command="add", description="Добавить платёж в этот чат"),
        BotCommand(command="list", description="Общий список платежей"),
        BotCommand(command="total", description="Общие расходы чата"),
        BotCommand(command="settings", description="Настройки чата и времени"),
        BotCommand(command="help", description="Справка"),
        BotCommand(command="cancel", description="Отменить текущий ввод"),
    ]
    await bot.set_my_commands(private_cmds, scope=BotCommandScopeAllPrivateChats())
    await bot.set_my_commands(group_cmds, scope=BotCommandScopeAllGroupChats())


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
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    fx_service = FxRatesService(db)
    alerts = OwnerAlerts(bot, settings.owner_chat_id)
    run_marker = RunMarker(settings.state_dir / "payping.running")
    scheduler = ReminderScheduler(
        bot=bot,
        db=db,
        interval_seconds=settings.scheduler_interval_seconds,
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
