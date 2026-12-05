from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from payping.dates import add_months, format_date_ru, space_zone
from payping.db import Database
from payping.formatting import esc, format_totals_pages
from payping.handlers.helpers import ensure_chat_space, render_panel, safe_edit_or_send, space_today
from payping.keyboards import totals_kb
from payping.models import Space, format_money
from payping.rates import FxRatesService, billing_occurrences, compute_totals, convert_minor

router = Router(name="totals")


async def _build_totals_pages(
    db: Database,
    fx_service: FxRatesService,
    space: Space,
) -> list[str]:
    subs = await db.list_subscriptions(space.chat_id)
    needs_fx = any(
        not s.is_paused and s.currency != space.base_currency for s in subs
    )
    fx = await fx_service.get_rates() if needs_fx else None
    today = space_today(space)
    report = compute_totals(subs, space.base_currency, today, fx)
    tz = space_zone(space.timezone)
    start = today.replace(day=1)
    next_month = add_months(start, 1, 1)
    paid = await db.paid_amounts(
        space.chat_id,
        datetime.combine(start, time.min, tzinfo=tz),
        datetime.combine(next_month, time.min, tzinfo=tz),
    )
    details = format_totals_pages(report, space, paid_this_month=paid)
    if not subs and not paid:
        return details
    scheduled = sorted(
        (
            (due, sub.id, sub)
            for sub in subs
            if not sub.is_paused and not (sub.requires_confirmation and sub.next_billing_date < today)
            for due in billing_occurrences(sub, today, next_month - timedelta(days=1))
        ),
        key=lambda item: (item[0], item[1]),
    )
    amounts: dict[str, int] = defaultdict(int)
    for _, _, sub in scheduled:
        amounts[sub.currency] += sub.amount_minor
    rates = fx.rates if fx else {}
    converted = [
        convert_minor(amount, currency, space.base_currency, rates)
        for currency, amount in amounts.items()
    ]
    title = "<b>Сводка расходов</b>"
    if space.is_group:
        title = f"<b>Сводка расходов · {esc(space.title or 'Группа')}</b>"
    lines = [title, ""]
    if not scheduled:
        lines.append("До конца месяца платежей нет.")
    else:
        if None in converted:
            lines.append("<b>До конца месяца</b> · курс недоступен")
        else:
            amount = sum(value for value in converted if value is not None)
            marker = "≈ " if any(currency != space.base_currency for currency in amounts) else ""
            lines.append(f"<b>До конца месяца · {marker}{esc(format_money(amount, space.base_currency))}</b>")
        lines.append("")
        for due, _, sub in scheduled[:5]:
            lines.append(
                f"{format_date_ru(due, today)} · {esc(sub.name)} · "
                f"{esc(format_money(sub.amount_minor, sub.currency))}"
            )
        if len(scheduled) > 5:
            lines.append(f"<i>И ещё {len(scheduled) - 5}</i>")
    if paid:
        lines.extend(["", "<i>Отмечено оплаченным в этом месяце · см. «Подробнее»</i>"])
    return ["\n".join(lines), *details]


@router.message(Command("total"))
async def cmd_total(
    message: Message,
    db: Database,
    fx_service: FxRatesService,
) -> None:
    space = await ensure_chat_space(db, message)
    pages = await _build_totals_pages(db, fx_service, space)
    await render_panel(db, message, None, pages[0], reply_markup=totals_kb(0, len(pages)))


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
    await safe_edit_or_send(db, call, pages[page], reply_markup=totals_kb(page, len(pages)))
