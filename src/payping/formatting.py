from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from payping.dates import (
    MONTHS_GENITIVE_RU,
    MONTHS_PREPOSITIONAL_RU,
    days_until,
    format_date_ru,
    format_day_ru,
    format_days_left_ru,
    format_moment_ru,
    format_remind_days_ru,
    timezone_label,
)
from payping.models import (
    BillingPeriod,
    DueReminderItem,
    Space,
    Subscription,
    TotalsReport,
    currency_symbol,
    format_money,
    format_period_label,
)
from payping.parsing import parse_payment_method, parse_period_input
from payping.rates import yearly_equivalent_minor


def esc(text: str) -> str:
    return html.escape(text, quote=False)


def format_misread(raw: str, hint: str, problem: str = "") -> str:
    """An answer that does not fit: what is wrong with it and how to write it."""
    if not problem:
        shown = " ".join(raw.split())
        problem = f"Не понял «{esc(shown if len(shown) <= 40 else shown[:39] + '…')}»."
    return f"<b>{problem}</b> {hint}".rstrip()


def _reminders(days: list[int], separator: str = " · ") -> str:
    """«Напомню · за 2 дня и в день оплаты» or «Напоминания · выключены»."""
    title = "Напомню" if days else "Напоминания"
    return f"{title}{separator}{format_remind_days_ru(days)}"


def _money_html(amount: int, code: str, *, whole: bool = False) -> str:
    return esc(format_money(amount, code, whole=whole))


def _average_html(amount: int | None, currency: str, *, approximate: bool = False) -> str:
    """A figure per month or year: its cents matter only while it is small."""
    amount = amount or 0
    whole = approximate or amount >= 100_00
    return f"{'≈ ' if approximate else ''}{_money_html(amount, currency, whole=whole)}"


def _join_currency_map(by_currency: dict[str, int], *, average: bool = False) -> str:
    if not by_currency:
        return "0"
    show = _average_html if average else _money_html
    return " + ".join(show(value, code) for code, value in sorted(by_currency.items()))


def _quote(lines: list[str]) -> str:
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def _monthly_equiv_note(sub: Subscription) -> str:
    if not sub.is_recurring or sub.billing_period == BillingPeriod.MONTHLY:
        return ""
    amount = sub.amount_on(sub.next_billing_date)
    monthly = round(yearly_equivalent_minor(amount, sub.billing_period) / 12)
    if monthly <= 0:
        return ""
    return f" <i>(≈ {_money_html(monthly, sub.currency, whole=True)} в месяц)</i>"


def _when(d: date, today: date) -> str:
    """Short date for list rows: «сегодня, 16 дек», «завтра, 17 дек» or «18 дек»."""
    short = format_date_ru(d, today)
    left = days_until(d, today)
    return f"{format_days_left_ru(left)}, {short}" if left in (0, 1) else short


def _due_phrase(d: date, today: date) -> str:
    """«завтра, 17 декабря» / «2 дня назад, 7 декабря»; only the date when it is far away."""
    return format_date_ru(d, today, full=True) if days_until(d, today) > 31 else format_day_ru(d, today)


def _due_label(automatic: bool) -> str:
    return "Списание" if automatic else "Оплатить"


def _total_html(amount: int | None, currency: str, approximate: bool) -> str:
    marker = "≈ " if approximate else ""
    return f"{marker}{_money_html(amount or 0, currency, whole=approximate)}"


def _payment_row(sub: Subscription, due: date, today: date) -> str:
    return (
        f"{_when(due, today)} · <b>{esc(sub.name)}</b> · "
        f"{_money_html(sub.amount_on(due), sub.currency)}"
    )


def format_home_text(
    space: Space,
    subs: list[Subscription],
    today: date,
    bot_name: str,
    *,
    attention: Sequence[DueReminderItem] = (),
    postponed: Mapping[int, datetime] | None = None,
    monthly_total: int | None = None,
    month_end_total: int | None = None,
    approximate: bool = False,
    month_end_approximate: bool = False,
    has_month_end_items: bool = False,
) -> str:
    """The main screen: what needs attention, then totals, then the nearest payments.

    ``postponed`` maps a payment to the local time its reminder was put off to.
    """
    if not subs:
        return _format_welcome(space, bot_name)
    lines: list[str] = []
    if attention:
        details = len(attention) == 1 and not space.is_group
        digest = format_reminder_digest(attention, today, include_details=details, max_rows=5)
        lines.extend([digest, ""])
    lines.append(
        f"<b>Общие платежи · {esc(space.title or 'Группа')}</b>"
        if space.is_group
        else "<b>Мои платежи</b>"
    )

    active = sorted(
        (sub for sub in subs if not sub.is_paused and not sub.is_archived),
        key=lambda sub: (sub.next_billing_date, sub.id),
    )
    if any(sub.is_recurring for sub in active):
        if monthly_total is None:
            lines.append("<i>Итог за месяц появится, когда загрузится курс валют</i>")
        else:
            total = _average_html(monthly_total, space.base_currency, approximate=approximate)
            lines.append(f"<b>{total}</b> в месяц")
    if has_month_end_items and month_end_total is not None:
        rest = _total_html(month_end_total, space.base_currency, month_end_approximate)
        lines.append(f"<i>До конца {MONTHS_GENITIVE_RU[today.month]} ещё {rest}</i>")

    shown = {item.sub.id for item in attention if item.kind != "promo"}
    later = {sub_id: at for sub_id, at in (postponed or {}).items() if sub_id not in shown}
    put_off = [sub for sub in active if sub.id in later]
    if put_off:
        rows = [
            f"{_payment_row(sub, sub.next_billing_date, today)}\n"
            f"   <i>напомню {format_moment_ru(later[sub.id], today)}</i>"
            for sub in put_off[:3]
        ]
        if len(put_off) > len(rows):
            rows.append(f"<i>И ещё {len(put_off) - len(rows)}</i>")
        lines.extend(["", "<b>Отложено</b>", _quote(rows)])

    upcoming = [sub for sub in active if sub.id not in shown and sub.id not in later]
    if upcoming:
        rows = [_payment_row(sub, sub.next_billing_date, today) for sub in upcoming[:4]]
        lines.extend(["", "<b>Дальше</b>" if shown else "<b>Ближайшие платежи</b>", _quote(rows)])
        if len(upcoming) > len(rows):
            lines.append(f"<i>Ещё {len(upcoming) - len(rows)} — в разделе «Платежи»</i>")

    if not active:
        paused = sum(1 for sub in subs if sub.is_paused and not sub.is_settled)
        note = (
            f"На паузе: {paused}. Возобновить можно в разделе «Платежи»."
            if paused
            else "Всё оплачено, новых платежей пока нет."
        )
        lines.extend(["", f"<i>{note}</i>"])
    return "\n".join(lines)


def _format_welcome(space: Space, bot_name: str) -> str:
    if space.is_group:
        return "\n".join(
            [
                f"<b>Общие платежи · {esc(space.title or 'Группа')}</b>",
                "Подписки и счета этого чата в одном месте. Напомню о каждом платеже заранее.",
                "",
                "<b>Как добавить первый платёж</b>",
                _quote(
                    [
                        "· Кнопкой ниже — в личке, без лишних сообщений в чате",
                        "· Одной строкой: <code>/add Spotify 7.49$ 18</code>",
                    ]
                ),
            ]
        )
    return "\n".join(
        [
            f"<b>Привет! Я {esc(bot_name)}</b>",
            "Напомню о подписках и счетах заранее и посчитаю, сколько уходит в месяц.",
            "",
            "<b>Добавь первый платёж</b>",
            _quote(
                [
                    "· Одной строкой: <code>Netflix 799 16</code>",
                    "· Скриншотом подписки из приложения или почты",
                    "· По шагам — кнопкой ниже",
                ]
            ),
        ]
    )


def format_list_text(
    subs: list[Subscription],
    space: Space,
    page: int,
    page_size: int,
    *,
    archived: bool = False,
    sort_by: str = "date",
    monthly_total: int | None = None,
    approximate: bool = False,
) -> str:
    title = "Архив" if archived else "Платежи"
    if space.is_group:
        title += f" · {esc(space.title or 'Группа')}"
    pages = max(1, (len(subs) + page_size - 1) // page_size)
    if not subs:
        hint = (
            "Архив пуст. Сюда попадают платежи, которые больше не нужны, вместе с историей."
            if archived
            else f"Здесь появятся {'общие' if space.is_group else 'твои'} платежи."
        )
        return f"<b>{title}</b>\n\n<i>{hint}</i>"
    page_label = (
        f" · <i>стр. {min(max(page, 0), pages - 1) + 1} из {pages}</i>" if pages > 1 else ""
    )
    header = f"<b>{title}</b>{page_label}"
    if archived:
        return f"{header}\n<i>Открой платёж, чтобы вернуть его или удалить насовсем</i>"
    meta_parts: list[str] = []
    if monthly_total is not None and any(sub.is_recurring and not sub.is_paused for sub in subs):
        total = _average_html(monthly_total, space.base_currency, approximate=approximate)
        meta_parts.append(f"<b>{total}</b> в месяц")
    paused_count = sum(1 for sub in subs if sub.is_paused and not sub.is_settled)
    if paused_count:
        meta_parts.append(f"на паузе: {paused_count}")
    lines = [header]
    if meta_parts:
        lines.append(" · ".join(meta_parts))
    lines.append(
        "<i>Сначала самые дорогие</i>" if sort_by == "cost" else "<i>Сначала ближайшие</i>"
    )
    return "\n".join(lines)


def format_subscription_card(
    sub: Subscription,
    today: date,
    *,
    space_title: str | None = None,
) -> str:
    period_label = format_period_label(sub.billing_period).lower()
    header = f"<b>{esc(sub.name)}</b>"
    if sub.is_archived:
        header += " · <i>в архиве</i>"
    elif sub.is_settled:
        header += " · <i>оплачен</i>"
    elif sub.is_paused:
        header += " · <i>на паузе</i>"
    lines = [header]
    if space_title:
        lines.append(f"<i>Чат «{esc(space_title)}»</i>")

    amount = _money_html(sub.amount_on(sub.next_billing_date), sub.currency)
    lines.append(f"<b>{amount}</b> · {esc(period_label)}{_monthly_equiv_note(sub)}")

    details: list[str] = []
    if sub.is_archived:
        details.append(f"Последняя дата · {format_date_ru(sub.next_billing_date, today, full=True)}")
    elif sub.is_settled:
        details.append(f"Оплата за {format_date_ru(sub.next_billing_date, today, full=True)} отмечена")
    elif sub.is_paused:
        details.append("Напоминаний не будет, пока платёж на паузе")
    else:
        overdue = sub.requires_confirmation and sub.next_billing_date < today
        label = "Нужно было оплатить" if overdue else _due_label(not sub.requires_confirmation)
        details.append(f"{label} · <b>{_due_phrase(sub.next_billing_date, today)}</b>")
    if sub.is_recurring and not sub.is_archived:
        details.append(
            "Оплачиваю сам · отмечаю кнопкой «Оплачено»"
            if sub.manual_payment
            else "Списывается автоматически"
        )
    if not sub.is_paused and not sub.is_archived:
        details.append(_reminders(sub.remind_days))

    method = parse_payment_method(sub.payment_method)
    if method:
        details.append(f"Способ оплаты · {esc(method)}")
    elif not sub.is_archived and parse_period_input(sub.payment_method):
        details.append(
            f"В способе оплаты записано «{esc(sub.payment_method)}». "
            "Похоже на период — выбери его кнопкой ниже."
        )

    if sub.promo_end_date:
        promo_line = f"Промо-цена до {format_date_ru(sub.promo_end_date, today, full=True)}"
        if sub.promo_after_amount_minor:
            promo_line += f", потом {_money_html(sub.promo_after_amount_minor, sub.currency)}"
        details.append(promo_line)
    if sub.note:
        details.append(f"<i>{esc(sub.note)}</i>")

    lines.extend(["", _quote(details)])
    return "\n".join(lines)


def format_subscription_menu(sub: Subscription, today: date, section: str = "manage") -> str:
    del section  # Kept for signature compatibility; editing now lives on one flat screen.
    period = esc(format_period_label(sub.billing_period).lower())
    money = _money_html(sub.amount_on(sub.next_billing_date), sub.currency)
    next_payment = format_date_ru(sub.next_billing_date, today)
    return (
        f"<b>Изменить · {esc(sub.name)}</b>\n"
        f"{money} · {period} · {next_payment}\n"
        f"{_reminders(sub.remind_days, ' ')}\n\n"
        "<i>Выбери, что поменять</i>"
    )


_DATE_EXAMPLES = "<code>16</code>, <code>16.12</code> или <code>16 декабря</code>"


def format_edit_question(
    sub: Subscription, field: str, today: date, *, has_choices: bool = False
) -> str:
    """What to type to change ``field`` and what is there now."""
    amount = _money_html(sub.amount_on(sub.next_billing_date), sub.currency)
    title, current, question = {
        "name": ("название", "", "Напиши новое название."),
        "amount": (
            "сумма",
            f"<b>{amount}</b>",
            "Напиши новую, например <code>650</code> или <code>20$</code>.",
        ),
        "date": (
            "дата",
            f"<b>{_due_phrase(sub.next_billing_date, today)}</b>",
            f"Напиши новую: {_DATE_EXAMPLES}.",
        ),
        "period": (
            "период",
            esc(format_period_label(sub.billing_period).lower()),
            "Как часто списывается?" if sub.is_recurring else "Как часто платить?",
        ),
        "remind": ("напоминания", "", "За сколько дней напомнить? Можно выбрать несколько."),
        "method": (
            "способ оплаты",
            esc(sub.payment_method),
            "Выбери из сохранённых или напиши новый."
            if has_choices
            else "Напиши карту или счёт, например <code>Visa 4029</code>.",
        ),
        "note": (
            "заметка",
            "",
            f"{_quote([esc(sub.note)])}\nНапиши новую."
            if sub.note
            else "Напиши её — например, ссылку на отмену подписки.",
        ),
        "promo": (
            "промо-цена",
            f"до {format_date_ru(sub.promo_end_date, today, full=True)}" if sub.promo_end_date else "",
            "До какого числа она действует? Например, <code>16.02</code>.",
        ),
    }[field]
    now = f"Сейчас {current}. " if current else ""
    return f"<b>{esc(sub.name)} · {title}</b>\n{now}{question}"


def format_draft_card(draft: dict[str, Any], today: date) -> str:
    next_dt = draft.get("next_billing_date")
    date_label = "…"
    if next_dt:
        date_label = f"<b>{_due_phrase(date.fromisoformat(next_dt), today)}</b>"
    amount = draft.get("amount_minor")
    money = f"<b>{_money_html(amount, draft['currency'])}</b>" if amount is not None else "…"
    period_label = (
        "<i>выбери период</i>"
        if draft.get("needs_period")
        else esc(format_period_label(draft["billing_period"]).lower())
    )

    lines = ["<b>Новый платёж</b>"]
    if draft.get("queue"):
        lines[0] += f" · <i>потом ещё {len(draft['queue'])}</i>"
    if draft.get("target_chat_title"):
        lines.append(f"<i>Для чата «{esc(draft['target_chat_title'])}»</i>")
    if amount is None and not next_dt and not draft.get("name"):
        return "\n".join(lines)
    lines.append("")

    card_rows = []
    if draft.get("name"):
        card_rows.append(f"Название · <b>{esc(draft['name'])}</b>")
    if amount is not None:
        card_rows.append(f"Сумма · {money} · {period_label}")
    if next_dt:
        label = _due_label(draft["billing_period"] != BillingPeriod.ONCE)
        card_rows.append(f"{label} · {date_label}")
    if next_dt or draft["mode"] in {"options", "reminders", "remind_text"}:
        card_rows.append(_reminders(draft["remind_days"]))
    if draft.get("payment_method"):
        card_rows.append(f"Способ оплаты · {esc(draft['payment_method'])}")
    if draft.get("promo_end_date"):
        p_dt = date.fromisoformat(draft["promo_end_date"])
        promo_line = f"Промо-цена до {format_date_ru(p_dt, today, full=True)}"
        if draft.get("promo_after_amount_minor"):
            promo_line += (
                f", потом {_money_html(draft['promo_after_amount_minor'], draft['currency'])}"
            )
        card_rows.append(promo_line)
    if draft.get("note"):
        card_rows.append(f"<i>{esc(draft['note'])}</i>")

    lines.append(_quote(card_rows))
    return "\n".join(lines)


def _paginate_sections(
    title: str, intro: list[str], sections: list[tuple[str, list[str]]]
) -> list[str]:
    """Paginate structured sections without ever leaving an unclosed <blockquote>."""
    pages: list[str] = []
    cur = "\n".join(intro)

    def _fits(base: str, addition: str) -> bool:
        candidate = f"{base}\n\n{addition}" if base else addition
        return len(candidate.encode("utf-16-le")) <= 8192

    for heading, body_lines in sections:
        block = f"<b>{heading}</b>\n{_quote(body_lines)}" if heading else _quote(body_lines)
        if _fits(cur, block):
            cur = f"{cur}\n\n{block}" if cur else block
            continue
        # Section doesn't fit as a whole — split its rows cleanly into balanced quote chunks.
        chunk_rows: list[str] = []
        part_heading = heading
        for row in body_lines:
            test_rows = [*chunk_rows, row]
            test_block = (
                f"<b>{part_heading}</b>\n{_quote(test_rows)}"
                if part_heading
                else _quote(test_rows)
            )
            if _fits(cur, test_block):
                chunk_rows = test_rows
                continue
            if chunk_rows:
                done_block = (
                    f"<b>{part_heading}</b>\n{_quote(chunk_rows)}"
                    if part_heading
                    else _quote(chunk_rows)
                )
                cur = f"{cur}\n\n{done_block}" if cur else done_block
                pages.append(cur)
                cur = f"{title} · <i>продолжение</i>"
                chunk_rows = [row]
                part_heading = heading
            else:
                if cur:
                    pages.append(cur)
                cur = f"{title} · <i>продолжение</i>"
                chunk_rows = [row]
                part_heading = heading
        if chunk_rows:
            done_block = (
                f"<b>{part_heading}</b>\n{_quote(chunk_rows)}"
                if part_heading
                else _quote(chunk_rows)
            )
            if _fits(cur, done_block):
                cur = f"{cur}\n\n{done_block}" if cur else done_block
            else:
                if cur:
                    pages.append(cur)
                cur = f"{title} · <i>продолжение</i>\n\n{done_block}"

    if cur:
        pages.append(cur)
    return pages


def format_totals_overview(
    report: TotalsReport,
    space: Space,
    today: date,
    scheduled: list[tuple[date, Subscription]],
    *,
    month_end_total: int | None,
    month_end_approximate: bool,
    paid_this_month: dict[str, int] | None = None,
) -> str:
    title = (
        f"<b>Расходы · {esc(space.title or 'Группа')}</b>"
        if space.is_group
        else "<b>Расходы</b>"
    )
    lines = [title]
    if report.monthly_by_currency:
        if report.total_base_monthly is None or report.total_base_yearly is None:
            lines.append(
                f"<i>Нет курса для {esc(', '.join(report.unconverted_currencies))}, "
                "итог посчитаю позже</i>"
            )
        else:
            converted = any(cur != report.base_currency for cur in report.monthly_by_currency)
            code = report.base_currency
            month = _average_html(report.total_base_monthly, code, approximate=converted)
            year = _average_html(report.total_base_yearly, code, approximate=converted)
            lines.append(f"<b>{month}</b> в месяц")
            lines.append(f"<i>{year} в год</i>")

    month_gen = MONTHS_GENITIVE_RU[today.month]
    if not scheduled:
        lines.extend(["", f"<i>До конца {month_gen} списаний больше нет.</i>"])
    else:
        if month_end_total is None:
            heading = f"<b>До конца {month_gen}</b>"
        else:
            rem = _total_html(month_end_total, space.base_currency, month_end_approximate)
            heading = f"<b>До конца {month_gen} · {rem}</b>"
        rows = [_payment_row(sub, due, today) for due, sub in scheduled[:5]]
        if len(scheduled) > 5:
            rows.append(f"<i>И ещё {len(scheduled) - 5}</i>")
        lines.extend(["", heading, _quote(rows)])

    if paid_this_month:
        lines.extend(
            [
                "",
                (f"Отмечено оплат в {MONTHS_PREPOSITIONAL_RU[today.month]} · "
                f"<b>{_join_currency_map(paid_this_month)}</b>"),
            ]
        )
    return "\n".join(lines)


def format_totals_pages(
    report: TotalsReport,
    space: Space,
    *,
    paid_this_month: dict[str, int] | None = None,
) -> list[str]:
    title = (
        f"<b>Подробнее · {esc(space.title or 'Группа')}</b>"
        if space.is_group
        else "<b>Расходы подробнее</b>"
    )
    if (
        report.active_recurring_count == 0
        and report.once_count == 0
        and report.paused_count == 0
        and not paid_this_month
    ):
        add_hint = "/add ChatGPT 20$ 16" if space.is_group else "ChatGPT 20$ 16"
        return [
            (
                "<b>Расходы</b>\n"
                "<i>Пока нечего считать — добавь первый платёж</i>\n\n"
                f"Например, напиши: <code>{add_hint}</code>"
            )
        ]

    meta_parts = [f"Регулярных: {report.active_recurring_count}"]
    if report.once_count:
        meta_parts.append(f"разовых: {report.once_count}")
    if report.paused_count:
        meta_parts.append(f"на паузе: {report.paused_count}")
    intro = [title, f"<i>{' · '.join(meta_parts)}</i>"]
    sections: list[tuple[str, list[str]]] = []

    if report.monthly_by_currency:
        rate_note = ""
        if report.total_base_monthly is None or report.total_base_yearly is None:
            cur_lines = [f"Нет курса для {esc(', '.join(report.unconverted_currencies))}"]
        else:
            converted = any(cur != report.base_currency for cur in report.monthly_by_currency)
            code = report.base_currency
            month = _average_html(report.total_base_monthly, code, approximate=converted)
            year = _average_html(report.total_base_yearly, code, approximate=converted)
            cur_lines = [f"<b>{month}</b> в месяц · <b>{year}</b> в год"]
            if converted:
                currencies = _join_currency_map(report.monthly_by_currency, average=True)
                cur_lines.append(f"В валютах · {currencies} в месяц")
            if converted and report.rates_is_fallback:
                rate_note = "Курс ориентировочный"
            elif converted and report.rates_date:
                rate_note = f"Курс на {report.rates_date.strftime('%d.%m.%Y')}"
        if rate_note:
            cur_lines.append(f"<i>{rate_note}</i>")
        sections.append(("В среднем", cur_lines))

    def _window(label: str, window) -> str:
        if not window.count:
            return f"{label} · списаний нет"
        return (
            f"{label} · <b>{_join_currency_map(window.by_currency)}</b> "
            f"<i>({window.count} шт.)</i>"
        )

    sections.append(
        (
            "Скоро спишется",
            [_window("7 дней", report.upcoming_7d), _window("30 дней", report.upcoming_30d)],
        )
    )

    if report.monthly_base_by_payment_method:
        method_lines = []
        for method, amount in report.monthly_base_by_payment_method.items():
            value = "нет курса"
            if amount is not None:
                currencies = report.by_payment_method[method]
                converted = any(cur != report.base_currency for cur in currencies)
                average = _average_html(amount, report.base_currency, approximate=converted)
                value = f"<b>{average}</b>"
            method_lines.append(f"{esc(method)} · {value}")
        sections.append(("По способам оплаты, в месяц", method_lines))

    return _paginate_sections(title, intro, sections)


def format_totals_text(report: TotalsReport, space: Space) -> str:
    return format_totals_pages(report, space)[0]


def format_payment_method_card(
    label: str,
    space: Space,
    today: date,
    scheduled: list[tuple[date, Subscription]],
    *,
    total_count: int,
    monthly_total: int | None,
    monthly_approximate: bool,
    month_end_total: int | None,
    month_end_approximate: bool,
) -> str:
    lines = [f"<b>{esc(label)}</b>"]
    if monthly_total is not None:
        total = _average_html(monthly_total, space.base_currency, approximate=monthly_approximate)
        lines.append(f"<b>{total}</b> в месяц")
    lines.append(f"<i>Платежей: {total_count}</i>")

    month_gen = MONTHS_GENITIVE_RU[today.month]
    if not scheduled:
        lines.extend(["", f"<i>До конца {month_gen} списаний нет.</i>"])
    else:
        if month_end_total is None:
            header = f"<b>До конца {month_gen}</b>"
        else:
            total_s = _total_html(month_end_total, space.base_currency, month_end_approximate)
            header = f"<b>До конца {month_gen} · {total_s}</b>"
        rows = [_payment_row(sub, due, today) for due, sub in scheduled[:5]]
        if len(scheduled) > 5:
            rows.append(f"<i>И ещё {len(scheduled) - 5}</i>")
        lines.extend(["", header, _quote(rows)])
    return "\n".join(lines)


def format_settings_text(space: Space) -> str:
    title = (
        f"<b>Настройки · {esc(space.title or 'Группа')}</b>"
        if space.is_group
        else "<b>Настройки</b>"
    )
    reminders = f"в {space.reminder_hour:02d}:{space.reminder_minute:02d}"
    if not space.is_group:
        reminders += (
            ", на главном экране" if space.reminders_on_home else ", отдельным сообщением"
        )
    rows = [
        f"Напоминания · <b>{reminders}</b>",
        f"Часовой пояс · <b>{esc(timezone_label(space.timezone))}</b>",
        (f"Валюта итогов · <b>{esc(space.base_currency)} "
        f"({esc(currency_symbol(space.base_currency))})</b>"),
    ]
    if space.is_group:
        policy_txt = (
            "все участники" if space.group_edit_policy == "all" else "только администраторы"
        )
        rows.append(f"Менять платежи могут · <b>{policy_txt}</b>")
        if space.thread_id is not None:
            rows.append("Напоминания приходят · <b>в выбранную тему</b>")
    return "\n".join([title, "", _quote(rows)])


def format_reminder_settings_text(space: Space) -> str:
    rows = [
        "<b>На главном экране</b> — срочный платёж встаёт в нём первым, в чате одно сообщение",
        "<b>Отдельным сообщением</b> — под главным экраном",
    ]
    when = f"<b>{space.reminder_hour:02d}:{space.reminder_minute:02d}</b>"
    return (
        f"<b>Напоминания</b>\nПриходят в {when} с уведомлением, когда подходит срок. "
        f"Где их показывать?\n\n{_quote(rows)}"
    )


def format_erase_confirm_text(own_count: int, group_count: int) -> str:
    rows = [
        (f"Все платежи этого чата ({own_count}), история оплат и настройки"
         if own_count
         else "Настройки и история этого чата"),
        "Черновики и незавершённые диалоги",
    ]
    if group_count:
        rows.append(
            f"В группах твои платежи ({group_count}) останутся для участников, "
            "но без твоего имени"
        )
    return "\n".join(
        [
            "<b>Удалить мои данные?</b>",
            "Сотру всё, что храню о тебе:",
            _quote(rows),
            (
                "<i>Отменить это нельзя. Резервные копии на сервере обновляются за 14 дней. "
                "Сначала можно скачать экспорт.</i>"
            ),
        ]
    )


ERASED_TEXT = (
    "<b>Данные удалены</b>\n"
    "Я больше ничего не храню о тебе. Чтобы начать заново, отправь /start."
)


def format_help_text(bot_name: str, *, is_group: bool) -> str:
    prefix = "/add " if is_group else ""
    examples = [
        f"<code>{prefix}Netflix 799 16</code> — 16-го каждый месяц",
        f"<code>{prefix}ChatGPT 20$ завтра Visa</code> — с картой",
        f"<code>{prefix}Домен 1500 раз в год 19 ноября</code>",
        f"<code>{prefix}Связь 750 25 числа каждые 30 дней</code>",
    ]
    commands = [
        *([] if is_group else ["/menu — главный экран"]),
        "/add — добавить платёж",
        "/list — все платежи",
        "/total — расходы",
        "/settings — напоминания, часовой пояс, экспорт",
        "/cancel — отменить ввод",
    ]
    reminders = "<b>Напоминания</b> приходят заранее и в день оплаты. " + (
        "За сколько дней — выбирается в самом платеже, время — в настройках."
        if is_group
        else "За сколько дней — выбирается в самом платеже, время и вид — в настройках."
    )
    extra = (
        "В группе выбирай команды из меню, а когда бот что-то спрашивает — "
        "отвечай на его сообщение."
        if is_group
        else "Можно прислать скриншот подписки — я сам заполню карточку. "
        "Для общих платежей с семьёй добавь меня в группу из настроек."
    )
    return "\n".join(
        [
            f"<b>Как пользоваться {esc(bot_name)}</b>",
            "",
            "<b>Добавить платёж</b> — напиши название, сумму и дату:",
            _quote(examples),
            (
                "<i>Можно несколько сразу, каждый с новой строки. Без валюты считаю в основной, "
                "без периода — раз в месяц.</i>"
            ),
            "",
            reminders,
            "",
            "<b>Команды</b>",
            _quote(commands),
            "",
            extra,
        ]
    )


def format_postpone_text(sub: Subscription, today: date) -> str:
    amount = _money_html(sub.amount_on(sub.next_billing_date), sub.currency)
    when = _due_phrase(sub.next_billing_date, today)
    rows = [f"<b>{esc(sub.name)}</b> · <b>{amount}</b>", when[0].upper() + when[1:]]
    return f"<b>Когда напомнить?</b>\n{_quote(rows)}"


def _reminder_details(sub: Subscription, include_details: bool) -> list[str]:
    if not include_details:
        return []
    extra: list[str] = []
    method = parse_payment_method(sub.payment_method)
    if method:
        extra.append(esc(method))
    if sub.note:
        extra.append(f"<i>{esc(sub.note)}</i>")
    return extra


def _reminder_title(items: list[DueReminderItem]) -> str:
    """The heading of payments of one kind; it also opens the push notification."""
    first = items[0]
    if first.kind == "overdue":
        return "Не оплачено"
    when = format_days_left_ru(first.days_before)
    if first.kind == "promo":
        return (
            f"Промо-цена заканчивается {when}" if len(items) == 1 else "Заканчиваются промо-цены"
        )
    if len(items) == 1:
        if first.days_before < 0:
            return f"Списание было {when}"
        action = "нужно оплатить" if first.sub.requires_confirmation else "спишется"
        return f"{when.capitalize()} {action}"
    today = [item for item in items if item.days_before == 0]
    if len(today) == len(items):
        return "Платежи сегодня"
    return "Платежи сегодня и скоро" if today else "Скоро платежи"


def _reminder_facts(item: DueReminderItem, today: date, *, alone: bool) -> tuple[str, str]:
    """(amount, date) of a reminder. The date is exact even when a heading says «завтра»."""
    sub = item.sub
    if item.kind == "promo":
        assert sub.promo_end_date is not None
        until = f"до {format_date_ru(sub.promo_end_date, today, full=True)}"
        if sub.promo_after_amount_minor:
            until += f", потом <b>{_money_html(sub.promo_after_amount_minor, sub.currency)}</b>"
        return _money_html(sub.amount_on(sub.promo_end_date), sub.currency), until
    due = sub.next_billing_date
    # The heading of a single payment already has the relative word.
    obvious = alone and item.kind == "billing"
    when = format_date_ru(due, today, full=True) if obvious else _due_phrase(due, today)
    return _money_html(sub.amount_on(due), sub.currency), when


def format_reminder_digest(
    items: Sequence[DueReminderItem],
    today: date,
    *,
    include_details: bool = True,
    max_rows: int | None = None,
) -> str:
    """Payments that need attention, grouped by kind. ``max_rows`` limits every group."""
    if len(items) == 1:
        item = items[0]
        amount, when = _reminder_facts(item, today, alone=True)
        rows = [
            f"<b>{esc(item.sub.name)}</b> · <b>{amount}</b>",
            when[0].upper() + when[1:],
            *(_reminder_details(item.sub, include_details) if item.kind != "promo" else []),
        ]
        return f"<b>{_reminder_title([item])}</b>\n{_quote(rows)}"

    sections: list[str] = []
    for kind in ("billing", "overdue", "promo"):
        group = sorted((item for item in items if item.kind == kind), key=lambda i: i.order)
        if not group:
            continue
        rows = []
        for item in group[:max_rows]:
            amount, when = _reminder_facts(item, today, alone=len(group) == 1)
            marker = "●" if kind == "billing" and item.days_before == 0 else "·"
            row = f"{marker} <b>{esc(item.sub.name)}</b> · {amount} · {when}"
            details = _reminder_details(item.sub, include_details) if kind != "promo" else []
            if details:
                row += "\n   " + " · ".join(details)
            rows.append(row)
        if len(group) > len(rows):
            rows.append(f"<i>И ещё {len(group) - len(rows)} — в разделе «Платежи»</i>")
        sections.append(f"<b>{_reminder_title(group)}</b>\n{_quote(rows)}")
    return "\n\n".join(sections)


def format_handled_reminder(
    items: Sequence[DueReminderItem],
    today: date,
    *,
    paid: Sequence[tuple[Subscription, date]],
    postponed: Mapping[int, datetime],
    include_details: bool,
    fresh: bool,
) -> str:
    """A separate reminder after somebody has paid or put off some of its payments.

    Unless it is ``fresh``, nobody will update it tomorrow, so «завтра» must not appear in it.
    """
    waiting = [item for item in items if item.kind == "promo" or item.sub.id not in postponed]
    sections = []
    if waiting and fresh:
        sections.append(format_reminder_digest(waiting, today, include_details=include_details))
    elif waiting:
        rows = [
            f"· <b>{esc(item.sub.name)}</b>"
            f" · {_money_html(item.sub.amount_on(item.due), item.sub.currency)}"
            f" · {format_date_ru(item.due, today, full=True)}"
            for item in waiting
        ]
        sections.append(f"<b>Не оплачено</b>\n{_quote(rows)}")
    put_off = [item for item in items if item not in waiting]
    if put_off:
        rows = []
        for item in put_off:
            amount, when = _reminder_facts(item, today, alone=False)
            again = format_moment_ru(postponed[item.sub.id], today)
            rows.append(
                f"· <b>{esc(item.sub.name)}</b> · {amount} · {when}\n   <i>напомню {again}</i>"
            )
        sections.append(f"<b>Отложено</b>\n{_quote(rows)}")
    if paid:
        # Only exact dates: in a group this stays in the chat as a receipt.
        rows = [
            f"✓ <b>{esc(sub.name)}</b> · {_money_html(sub.amount_on(due), sub.currency)}"
            f" · за {format_date_ru(due, today, full=True)}"
            for sub, due in paid
        ]
        sub = paid[0][0]
        if len(paid) == 1 and not items and sub.is_recurring:
            following = "Следующая оплата" if sub.requires_confirmation else "Следующее списание"
            rows.append(f"{following} {format_date_ru(sub.next_billing_date, today, full=True)}")
        sections.append(f"<b>Оплачено</b>\n{_quote(rows)}")
    return "\n\n".join(sections)
