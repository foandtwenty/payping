from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime

from payping.formatting import (
    ERASED_TEXT,
    DueReminderItem,
    format_draft_card,
    format_erase_confirm_text,
    format_help_text,
    format_home_text,
    format_list_text,
    format_payment_method_card,
    format_reminder_digest,
    format_reminder_settings_text,
    format_settings_text,
    format_subscription_card,
    format_subscription_menu,
    format_totals_overview,
    format_totals_pages,
)
from payping.keyboards import (
    add_card_kb,
    base_currency_kb,
    delete_confirm_kb,
    erase_confirm_kb,
    export_kb,
    group_add_launch_kb,
    help_kb,
    main_menu_kb,
    payment_methods_kb,
    payment_receipt_kb,
    period_kb,
    quick_hint_kb,
    remind_days_kb,
    reminder_actions_kb,
    reminder_hour_kb,
    saved_payment_kb,
    settings_kb,
    subscription_card_kb,
    subscription_manage_kb,
    subscriptions_list_kb,
    timezone_kb,
    totals_kb,
    way_out_kb,
)
from payping.models import BillingPeriod, FxRatesSnapshot, Space, Subscription
from payping.rates import compute_totals

ALLOWED_SYMBOLS = {
    "✓",
    "○",
    "●",
    "‹",
    "›",
    "→",
    "·",
    "—",
    "…",
    "₽",
    "$",
    "€",
    "₸",
    "₺",
    "£",
    "₴",
    "₾",
    "֏",
    "¥",
}


def _has_colored_emoji(text: str) -> bool:
    for ch in text:
        if ch in ALLOWED_SYMBOLS:
            continue
        code = ord(ch)
        if code >= 0x1F000 or (0x2600 <= code <= 0x27BF):
            return True
    return False


def _sample_space(chat_type: str = "private") -> Space:
    return Space(
        chat_id=1 if chat_type == "private" else -100,
        chat_type=chat_type,
        title="Семья" if chat_type != "private" else "User",
        thread_id=12 if chat_type != "private" else None,
        timezone="Europe/Moscow",
        reminder_hour=10,
        reminder_minute=0,
        base_currency="RUB",
        group_edit_policy="all",
        is_active=True,
        invite_token="abcdef01",
        created_at="2026-12-01T00:00:00+00:00",
        updated_at="2026-12-01T00:00:00+00:00",
    )


def _sample_sub(sub_id: int = 1, name: str = "ChatGPT") -> Subscription:
    return Subscription(
        id=sub_id,
        chat_id=1,
        created_by_user_id=1,
        created_by_name="User",
        name=name,
        amount_minor=2000,
        currency="USD",
        billing_period=BillingPeriod.MONTHLY,
        next_billing_date=date(2026, 12, 16),
        anchor_day=16,
        remind_days=[2, 0],
        payment_method="Основная карта",
        note="Автосписание",
        promo_end_date=date(2027, 2, 16),
        promo_after_amount_minor=3000,
        is_paused=False,
        created_at="2026-12-01T00:00:00+00:00",
        updated_at="2026-12-01T00:00:00+00:00",
    )


def _reminders(
    auto: Subscription, other: Subscription, overdue: Subscription
) -> list[tuple[list[DueReminderItem], list[Subscription]]]:
    """Payments still to handle and payments already marked, as a reminder may list them."""
    today, late = DueReminderItem(auto, 0, "billing"), DueReminderItem(overdue, -3, "overdue")
    soon, promo = DueReminderItem(other, 1, "billing"), DueReminderItem(auto, 3, "promo")
    return [
        ([today], []),
        ([late], []),
        ([promo], []),
        ([today, soon], []),
        ([today, soon, late, promo], []),
        ([soon], [auto]),
        ([], [auto]),
        ([], [auto, other]),
    ]


def test_all_keyboards_have_no_colored_emojis_and_safe_button_widths() -> None:
    today = date(2026, 12, 5)
    dm = _sample_space("private")
    grp = _sample_space("supergroup")
    sub1 = _sample_sub(1, "ChatGPT")
    sub2 = _sample_sub(2, "Spotify Duo Ultra Long")
    overdue_sub = replace(
        sub1, id=3, name="Домашний интернет", next_billing_date=date(2026, 12, 2), manual_payment=True
    )
    keyboards = [
        main_menu_kb(dm, "pay_ping_bot", active_count=0, has_any=False),
        main_menu_kb(dm, active_count=60),
        main_menu_kb(grp, "pay_ping_bot", active_count=3),
        quick_hint_kb(),
        quick_hint_kb("Домашний интернет"),
        way_out_kb(),
        saved_payment_kb(sub2),
        help_kb(),
        help_kb(from_settings=True),
        group_add_launch_kb(grp, "pay_ping_bot"),
        period_kb("add:per", "add:show:review", "add:show:period_custom"),
        add_card_kb("review", None, BillingPeriod.MONTHLY, [2, 0]),
        add_card_kb("review", None, "every:180:days", [7, 2, 0]),
        add_card_kb("review", None, BillingPeriod.ONCE, [2, 0]),
        add_card_kb("review", "date", BillingPeriod.MONTHLY, [2, 0]),
        add_card_kb("review", "amount", BillingPeriod.MONTHLY, [2, 0]),
        add_card_kb("period", "period", BillingPeriod.MONTHLY, [2, 0], needs_period=True),
        add_card_kb("period_custom", "period_custom", BillingPeriod.MONTHLY, [2, 0]),
        # Several payments sent at once: the next one waits behind «Пропустить».
        add_card_kb("review", None, BillingPeriod.MONTHLY, [2, 0], queued=True),
        add_card_kb("review", "date", BillingPeriod.MONTHLY, [2, 0], queued=True),
        add_card_kb("review", "amount", BillingPeriod.MONTHLY, [2, 0], queued=True),
        add_card_kb("period", "period", "monthly", [2, 0], needs_period=True, queued=True),
        add_card_kb("method", "method", BillingPeriod.MONTHLY, [2, 0], clear="Убрать"),
        add_card_kb("promo_amount", "promo_amount", "monthly", [2, 0], clear="Не знаю"),
        payment_methods_kb({"token": "Visa 4029"}, "add:method", "add:show:options"),
        payment_receipt_kb(sub1),
        add_card_kb("options", None, BillingPeriod.MONTHLY, [2, 0]),
        add_card_kb("reminders", None, BillingPeriod.MONTHLY, [7, 2, 0]),
        remind_days_kb([2, 0], toggle_prefix="add:rem:t", custom_cb="x", done_cb="y"),
        subscriptions_list_kb(
            [overdue_sub, sub1, sub2, replace(sub1, id=4, is_paused=True)],
            dm,
            0,
            6,
            "pay_ping_bot",
            today=today,
            sort_by="date",
            archived_count=3,
        ),
        subscriptions_list_kb(
            [sub1, sub2], grp, 0, 6, "pay_ping_bot", today=today, sort_by="cost", archived_count=1
        ),
        subscription_card_kb(sub1, today=today),
        subscription_card_kb(sub1, today=date(2026, 12, 16)),
        subscription_card_kb(replace(sub1, is_paused=True), today=today),
        subscription_card_kb(replace(sub1, is_archived=True), today=today),
        subscription_manage_kb(sub1),
        subscription_manage_kb(replace(sub1, manual_payment=True)),
        subscription_manage_kb(replace(sub1, billing_period=BillingPeriod.ONCE)),
        delete_confirm_kb(1),
        *(
            reminder_actions_kb(items, paid, choosing_time=choosing)
            for items, paid in _reminders(sub1, sub2, overdue_sub)
            for choosing in (False, True)
        ),
        totals_kb(0, 2),
        totals_kb(0, 1),
        totals_kb(1, 3),
        settings_kb(dm, "pay_ping_bot"),
        settings_kb(grp, "pay_ping_bot", is_forum=True),
        settings_kb(replace(grp, group_edit_policy="admins"), "pay_ping_bot", is_forum=False),
        export_kb(),
        erase_confirm_kb(),
        timezone_kb("Europe/Moscow"),
        timezone_kb("Europe/Belgrade"),
        reminder_hour_kb(dm),
        reminder_hour_kb(replace(dm, reminder_mode="off")),
        base_currency_kb("RUB"),
        base_currency_kb("USD", expense_page=1),
    ]

    for kb in keyboards:
        for row in kb.inline_keyboard:
            cols = len(row)
            assert cols <= 4
            for btn in row:
                assert not _has_colored_emoji(btn.text), f"Colored emoji in button: {btn.text!r}"
                if cols == 2:
                    limit = 11 if btn.url else 15
                    assert len(btn.text) <= limit, f"Button too wide for 2 cols: {btn.text!r}"
                elif cols == 3:
                    assert len(btn.text) <= 10, f"Button too wide for 3 cols: {btn.text!r}"
                elif cols == 4:
                    assert len(btn.text) <= 6, f"Button too wide for 4 cols: {btn.text!r}"


def test_all_screens_are_monochrome_and_balanced_html() -> None:
    today = date(2026, 12, 5)
    dm = _sample_space("private")
    grp = _sample_space("supergroup")
    sub = _sample_sub()
    yearly_sub = replace(sub, id=2, name="Яндекс Плюс", amount_minor=449000, currency="RUB", billing_period=BillingPeriod.YEARLY)
    overdue_sub = replace(sub, id=3, name="Интернет", next_billing_date=date(2026, 12, 2), manual_payment=True)
    fx = FxRatesSnapshot("USD", {"USD": 1.0, "RUB": 100.0}, datetime(2026, 12, 5, tzinfo=UTC))
    report = compute_totals([sub, yearly_sub], "RUB", today, fx)
    draft = {
        "name": "ChatGPT",
        "amount_minor": 2000,
        "currency": "USD",
        "billing_period": BillingPeriod.MONTHLY,
        "next_billing_date": "2026-12-16",
        "remind_days": [2, 0],
        "mode": "review",
    }

    screens = [
        format_home_text(dm, [], today, "PayPing"),
        format_home_text(
            dm,
            [overdue_sub, sub],
            today,
            "PayPing",
            attention=[DueReminderItem(overdue_sub, -3, "overdue")],
            postponed={sub.id: datetime(2026, 12, 5, 15, 5)},
            monthly_total=200000,
            month_end_total=200000,
            approximate=True,
            month_end_approximate=True,
            has_month_end_items=True,
        ),
        format_home_text(grp, [], today, "PayPing"),
        format_list_text([sub], dm, 0, 6, monthly_total=200000, approximate=True, sort_by="cost"),
        format_subscription_card(sub, today),
        format_subscription_card(yearly_sub, today),
        format_subscription_menu(sub, today),
        format_draft_card(draft, today),
        format_totals_overview(
            report,
            dm,
            today,
            [(sub.next_billing_date, sub)],
            month_end_total=200000,
            month_end_approximate=True,
            paid_this_month={"RUB": 85000},
        ),
        *format_totals_pages(report, dm, paid_this_month={"RUB": 85000}),
        format_payment_method_card(
            "Основная карта",
            dm,
            today,
            [(sub.next_billing_date, sub)],
            total_count=2,
            monthly_total=237400,
            monthly_approximate=True,
            month_end_total=200000,
            month_end_approximate=True,
        ),
        format_settings_text(dm),
        format_settings_text(replace(grp, reminder_mode="off")),
        format_reminder_settings_text(dm),
        format_reminder_settings_text(replace(dm, reminder_mode="off")),
        format_settings_text(grp),
        format_help_text("PayPing", is_group=False),
        format_help_text("PayPing", is_group=True),
        format_reminder_digest(
            [DueReminderItem(sub, 0, "billing"), DueReminderItem(sub, 3, "promo")], today
        ),
        format_reminder_digest([DueReminderItem(overdue_sub, -3, "overdue")], today),
        format_reminder_digest(
            [
                DueReminderItem(sub, 0, "billing"),
                DueReminderItem(overdue_sub, -3, "overdue"),
                DueReminderItem(sub, 3, "promo"),
            ],
            today,
        ),
        format_erase_confirm_text(4, 2),
        format_erase_confirm_text(0, 0),
        ERASED_TEXT,
    ]
    for screen in screens:
        assert not _has_colored_emoji(screen), f"Colored emoji found in screen:\n{screen}"
        assert screen.count("<blockquote>") == screen.count("</blockquote>")
        assert screen.count("<b>") == screen.count("</b>")
        assert screen.count("<i>") == screen.count("</i>")
