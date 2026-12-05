from __future__ import annotations

from aiogram import Dispatcher

from payping.handlers import add_flow, common, settings, subscriptions, totals


def register_routers(dp: Dispatcher) -> None:
    dp.include_router(common.router)
    dp.include_router(add_flow.router)
    dp.include_router(subscriptions.router)
    dp.include_router(totals.router)
    dp.include_router(settings.router)
