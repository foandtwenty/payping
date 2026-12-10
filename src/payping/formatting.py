from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date
from typing import Any

from payping.dates import (
    MONTHS_GENITIVE_RU,
    MONTHS_PREPOSITIONAL_RU,
    days_until,
    format_date_ru,
    format_days_left_ru,
    format_remind_days_ru,
    timezone_label,
)
from payping.models import (
    BillingPeriod,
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


def _money_html(amount: int, code: str, *, whole: bool = False) -> str:
    return esc(format_money(amount, code, whole=whole))


def _join_currency_map(by_currency: dict[str, int], *, whole: bool = False) -> str:
    if not by_currency:
        return "0"
    return " + ".join(
        _money_html(val, cur, whole=whole) for cur, val in sorted(by_currency.items())
    )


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


def _full_date(d: date, today: date) -> str:
    """«16 декабря», with the year only when it differs from the current one."""
    text = format_date_ru(d, today, full=True)
    return text.removesuffix(f" {today.year}") if d.year == today.year else text


def _when(d: date, today: date) -> str:
    """Short date for list rows: «сегодня», «завтра» or «16 дек»."""
    left = days_until(d, today)
    if left == 0:
        return "сегодня"
    if left == 1:
        return "завтра"
    return format_date_ru(d, today)


def _due_phrase(d: date, today: date) -> str:
    """«16 декабря, через 7 дн.» / «сегодня» / «7 декабря, просрочено на 2 дн.»."""
    left = days_until(d, today)
    if left in (0, 1, 2):
        return format_days_left_ru(left)
    if left > 31:
        return _full_date(d, today)
    return f"{_full_date(d, today)}, {format_days_left_ru(left)}"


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
    monthly_total: int | None = None,
    month_end_total: int | None = None,
    base_currency: str | None = None,
    approximate: bool = False,
    month_end_approximate: bool = False,
    has_month_end_items: bool = False,
) -> str:
    currency = base_currency or space.base_currency
    title = (
        f"<b>Общие платежи · {esc(space.title or 'Группа')}</b>"
        if space.is_group
        else "<b>Мои платежи</b>"
    )
    if not subs:
        if space.is_group:
            return "\n".join(
                [
                    title,
                    ("Подписки и счета этого чата в одном месте. "
                    "Напомню о каждом списании заранее."),
                    "",
                    "<b>Как добавить первый платёж</b>",
                    _quote(
                        [
                            "· Кнопкой ниже — в личке, без спама в чате",
                            "· Одной строкой: <code>/add Spotify 7.49$ 18</code>",
                        ]
                    ),
                ]
            )
        return "\n".join(
            [
                f"<b>Привет! Я {esc(bot_name)}</b>",
                ("Напомню о подписках и регулярных платежах заранее "
                "и посчитаю, сколько уходит в месяц."),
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

    active = sorted(
        (sub for sub in subs if not sub.is_paused and not sub.is_archived),
        key=lambda sub: (sub.next_billing_date, sub.id),
    )
    lines = [title]

    if any(sub.is_recurring for sub in active):
        if monthly_total is None:
            lines.append("<i>Итог за месяц появится, когда загрузится курс валют</i>")
        else:
            lines.append(f"<b>{_total_html(monthly_total, currency, approximate)}</b> в месяц")
    if has_month_end_items and month_end_total is not None:
        lines.append(
            f"<i>До конца {MONTHS_GENITIVE_RU[today.month]} ещё "
            f"{_total_html(month_end_total, currency, month_end_approximate)}</i>"
        )

    attention = [
        sub for sub in active if sub.requires_confirmation and sub.next_billing_date < today
    ]
    upcoming = [sub for sub in active if sub not in attention]

    if attention:
        rows = [f"● {_payment_row(sub, sub.next_billing_date, today)}" for sub in attention[:3]]
        if len(attention) > len(rows):
            rows.append(f"<i>И ещё {len(attention) - len(rows)}</i>")
        lines.extend(["", "<b>Ждут отметки об оплате</b>", _quote(rows)])

    if upcoming:
        rows = [_payment_row(sub, sub.next_billing_date, today) for sub in upcoming[:4]]
        lines.extend(["", "<b>Ближайшие списания</b>", _quote(rows)])
        hidden = len(upcoming) - len(rows)
        if hidden > 0:
            lines.append(f"<i>Ещё {hidden} — в разделе «Платежи»</i>")

    if not active:
        paused_count = sum(1 for sub in subs if sub.is_paused and not sub.is_archived)
        note = (
            f"Все платежи на паузе ({paused_count}). Возобнови нужные в разделе «Платежи»."
            if paused_count
            else "Активных платежей пока нет."
        )
        lines.extend(["", f"<i>{note}</i>"])
    return "\n".join(lines)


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
            else "Здесь появятся твои платежи."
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
        meta_parts.append(
            f"<b>{_total_html(monthly_total, space.base_currency, approximate)}</b> в месяц"
        )
    paused_count = sum(1 for sub in subs if sub.is_paused)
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
    elif sub.is_paused:
        header += " · <i>на паузе</i>"
    lines = [header]
    if space_title:
        lines.append(f"<i>Чат «{esc(space_title)}»</i>")

    amount = _money_html(sub.amount_on(sub.next_billing_date), sub.currency)
    lines.append(f"<b>{amount}</b> · {esc(period_label)}{_monthly_equiv_note(sub)}")

    details: list[str] = []
    if sub.is_archived:
        details.append(f"Последняя дата · {_full_date(sub.next_billing_date, today)}")
    elif sub.is_paused:
        details.append("Напоминаний не будет, пока платёж на паузе")
    else:
        overdue = sub.requires_confirmation and sub.next_billing_date < today
        label = "Нужно было оплатить" if overdue else "Списание"
        details.append(f"{label} · <b>{_due_phrase(sub.next_billing_date, today)}</b>")
    if sub.is_archived:
        pass
    elif sub.is_recurring:
        details.append(
            "Оплачиваю сам · отмечаю кнопкой «Оплачено»"
            if sub.manual_payment
            else "Списывается автоматически"
        )
    else:
        details.append("Разовый платёж")
    if not sub.is_paused and not sub.is_archived:
        details.append(f"Напомню · {format_remind_days_ru(sub.remind_days)}")

    method = parse_payment_method(sub.payment_method)
    if method:
        details.append(f"Способ оплаты · {esc(method)}")
    elif not sub.is_archived and parse_period_input(sub.payment_method):
        details.append(
            f"В способе оплаты записано «{esc(sub.payment_method)}». "
            "Похоже на период — выбери его кнопкой ниже."
        )

    if sub.promo_end_date:
        promo_line = f"Промо-цена до {_full_date(sub.promo_end_date, today)}"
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
        f"Напомню {format_remind_days_ru(sub.remind_days)}\n\n"
        "<i>Выбери, что поменять</i>"
    )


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
        card_rows.append(f"Списание · {date_label}")
    if next_dt or draft["mode"] in {"options", "reminders", "remind_text"}:
        card_rows.append(f"Напомню · {format_remind_days_ru(draft['remind_days'])}")
    if draft.get("payment_method"):
        card_rows.append(f"Способ оплаты · {esc(draft['payment_method'])}")
    if draft.get("promo_end_date"):
        p_dt = date.fromisoformat(draft["promo_end_date"])
        promo_line = f"Промо-цена до {_full_date(p_dt, today)}"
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
            month_s = _total_html(report.total_base_monthly, report.base_currency, converted)
            year_s = _total_html(report.total_base_yearly, report.base_currency, converted)
            lines.append(f"<b>{month_s}</b> в месяц")
            lines.append(f"<i>{year_s} в год</i>")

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
            month = _total_html(report.total_base_monthly, report.base_currency, converted)
            year = _total_html(report.total_base_yearly, report.base_currency, converted)
            cur_lines = [f"<b>{month}</b> в месяц · <b>{year}</b> в год"]
            if converted:
                cur_lines.append(
                    f"В валютах · {_join_currency_map(report.monthly_by_currency)} в месяц"
                )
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
                value = f"<b>{_total_html(amount, report.base_currency, converted)}</b>"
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
        lines.append(
            f"<b>{_total_html(monthly_total, space.base_currency, monthly_approximate)}</b>"
            " в месяц"
        )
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
    rows = [
        f"Часовой пояс · <b>{esc(timezone_label(space.timezone))}</b>",
        f"Напоминания приходят в <b>{space.reminder_hour:02d}:{space.reminder_minute:02d}</b>",
        (f"Итоги считаю в <b>{esc(space.base_currency)} "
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
        f"<code>{prefix}ChatGPT 20$ 16 | Visa</code> — с картой",
        f"<code>{prefix}Домен 12$ 19.11.2027 год</code> — раз в год",
        f"<code>{prefix}Связь 750 25 30д</code> — раз в 30 дней",
    ]
    commands = [
        "/add — добавить платёж",
        "/list — все платежи",
        "/total — расходы",
        "/settings — настройки и экспорт",
        "/cancel — отменить ввод",
    ]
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
            "<i>Без валюты сумма считается в основной валюте, без периода — раз в месяц.</i>",
            "",
            "<b>Команды</b>",
            _quote(commands),
            "",
            extra,
        ]
    )


@dataclass(slots=True)
class DueReminderItem:
    sub: Subscription
    days_before: int
    kind: str  # "billing" | "overdue" | "promo"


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


def format_reminder_digest(
    items: list[DueReminderItem], today: date, *, include_details: bool = True
) -> str:
    billing = sorted(
        (i for i in items if i.kind == "billing"), key=lambda x: (x.days_before, x.sub.id)
    )
    promo_items = [i for i in items if i.kind == "promo"]
    overdue = sorted(
        (i for i in items if i.kind == "overdue"), key=lambda x: (x.days_before, x.sub.id)
    )

    if len(overdue) == 1 and not billing and not promo_items:
        sub = overdue[0].sub
        rows = [
            (f"<b>{esc(sub.name)}</b> · "
            f"<b>{_money_html(sub.amount_on(sub.next_billing_date), sub.currency)}</b>"),
            _due_phrase(sub.next_billing_date, today),
            *_reminder_details(sub, include_details),
        ]
        return "\n".join(
            [
                "<b>Оплата не отмечена</b>",
                _quote(rows),
                "<i>Если уже оплачено, нажми «Оплачено».</i>",
            ]
        )

    if len(billing) == 1 and not promo_items and not overdue:
        item = billing[0]
        sub = item.sub
        when = format_days_left_ru(item.days_before)
        title = "Сегодня списание" if item.days_before == 0 else f"Списание {when}"
        rows = [
            (f"<b>{esc(sub.name)}</b> · "
            f"<b>{_money_html(sub.amount_on(sub.next_billing_date), sub.currency)}</b>"),
            *([] if item.days_before == 0 else [_full_date(sub.next_billing_date, today)]),
            *_reminder_details(sub, include_details),
        ]
        return "\n".join([f"<b>{title}</b>", _quote(rows)])

    if not billing and overdue:
        title = "Не отмечена оплата"
    elif not billing:
        title = "Заканчивается промо-цена"
    elif all(i.days_before == 0 for i in billing):
        title = "Сегодня списания"
    elif any(i.days_before == 0 for i in billing):
        title = "Списания сегодня и скоро"
    else:
        title = "Скоро списания"
    lines: list[str] = [f"<b>{title}</b>"]
    if billing:
        rows = []
        for item in billing:
            sub = item.sub
            when = "сегодня" if item.days_before == 0 else format_days_left_ru(item.days_before)
            marker = "●" if item.days_before == 0 else "·"
            row = (
                f"{marker} <b>{esc(sub.name)}</b> · "
                f"{_money_html(sub.amount_on(sub.next_billing_date), sub.currency)} · {when}"
            )
            details = _reminder_details(sub, include_details)
            if details:
                row += "\n   " + " · ".join(details)
            rows.append(row)
        lines.append(_quote(rows))

    if overdue:
        rows = []
        for item in overdue:
            sub = item.sub
            row = (
                f"· <b>{esc(sub.name)}</b> · "
                f"{_money_html(sub.amount_on(sub.next_billing_date), sub.currency)} · "
                f"{format_days_left_ru(item.days_before)}"
            )
            details = _reminder_details(sub, include_details)
            if details:
                row += "\n   " + " · ".join(details)
            rows.append(row)
        if billing:
            lines.extend(["", "<b>Не отмечена оплата</b>"])
        lines.append(_quote(rows))

    if promo_items:
        rows = []
        for item in promo_items:
            sub = item.sub
            when = format_days_left_ru(item.days_before)
            after_txt = (
                f" → <b>{_money_html(sub.promo_after_amount_minor, sub.currency)}</b>"
                if sub.promo_after_amount_minor
                else ""
            )
            rows.append(
                f"· <b>{esc(sub.name)}</b> · {when}: "
                f"{_money_html(sub.amount_minor, sub.currency)}{after_txt}"
            )
        if billing or overdue:
            lines.extend(["", "<b>Заканчивается промо-цена</b>"])
        lines.append(_quote(rows))

    return "\n".join(lines)


def format_snooze_reminder(
    sub: Subscription, today: date, *, include_details: bool = True
) -> str:
    d_left = days_until(sub.next_billing_date, today)
    rows = [
        (f"<b>{esc(sub.name)}</b> · "
        f"<b>{_money_html(sub.amount_on(sub.next_billing_date), sub.currency)}</b>"),
        _due_phrase(sub.next_billing_date, today) if d_left else "сегодня",
        *_reminder_details(sub, include_details),
    ]
    return "\n".join(["<b>Напоминаю ещё раз</b>", _quote(rows)])
