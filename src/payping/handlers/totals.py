from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from payping.db import Database
from payping.formatting import format_totals_pages
from payping.handlers.helpers import ensure_chat_space, safe_edit_or_send, space_today
from payping.keyboards import totals_kb
from payping.models import Space
from payping.rates import FxRatesService, compute_totals

router = Router(name="totals")


async def _build_totals_pages(
    db: Database,
    fx_service: FxRatesService,
    space: Space,
) -> list[str]:
    subs = await db.list_subscriptions(space.chat_id)
    needs_fx = any(
        s.is_recurring and not s.is_paused and s.currency != space.base_currency for s in subs
    )
    fx = await fx_service.get_rates() if needs_fx else None
    report = compute_totals(subs, space.base_currency, space_today(space), fx)
    return format_totals_pages(report, space)


@router.message(Command("total"))
async def cmd_total(
    message: Message,
    db: Database,
    fx_service: FxRatesService,
) -> None:
    space = await ensure_chat_space(db, message)
    pages = await _build_totals_pages(db, fx_service, space)
    await message.answer(pages[0], reply_markup=totals_kb(0, len(pages)))


@router.callback_query(F.data == "nav:total")
@router.callback_query(F.data.regexp(r"^nav:total:[0-9]+$"))
async def cb_total(
    call: CallbackQuery,
    db: Database,
    fx_service: FxRatesService,
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    await call.answer()
    space = await ensure_chat_space(db, call.message)
    pages = await _build_totals_pages(db, fx_service, space)
    page_s = (call.data or "").split(":")[-1]
    page = min(int(page_s), len(pages) - 1) if page_s.isdecimal() else 0
    await safe_edit_or_send(call, pages[page], reply_markup=totals_kb(page, len(pages)))
