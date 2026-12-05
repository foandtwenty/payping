from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from payping.db import Database
from payping.formatting import format_totals_text
from payping.handlers.helpers import ensure_chat_space, safe_edit_or_send, space_today
from payping.keyboards import totals_kb
from payping.rates import FxRatesService, compute_totals

router = Router(name="totals")


async def _build_totals_text(
    db: Database,
    fx_service: FxRatesService,
    chat_id: int,
) -> str:
    space = await db.get_space(chat_id)
    assert space is not None
    subs = await db.list_subscriptions(space.chat_id)
    fx = await fx_service.get_rates()
    report = compute_totals(subs, space.base_currency, space_today(space), fx)
    return format_totals_text(report, space)


@router.message(Command("total"))
async def cmd_total(
    message: Message,
    db: Database,
    fx_service: FxRatesService,
) -> None:
    space = await ensure_chat_space(db, message)
    text = await _build_totals_text(db, fx_service, space.chat_id)
    await message.answer(text, reply_markup=totals_kb())


@router.callback_query(F.data == "nav:total")
async def cb_total(
    call: CallbackQuery,
    db: Database,
    fx_service: FxRatesService,
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    text = await _build_totals_text(db, fx_service, space.chat_id)
    await safe_edit_or_send(call, text, reply_markup=totals_kb())
    await call.answer()
