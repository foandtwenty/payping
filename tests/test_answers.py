from __future__ import annotations

from datetime import date

import pytest

from payping.handlers.answers import parse_answer

TODAY = date(2026, 12, 14)
PAYMENT = {
    "currency": "RUB",
    "billing_period": "monthly",
    "remind_days": [2, 0],
    "pending_promo_date": "2027-02-16",
}


def answer(field, raw, **payment):
    return parse_answer(field, raw, PAYMENT | payment, TODAY)


@pytest.mark.parametrize(
    ("field", "raw", "changes"),
    [
        ("amount", "650", {"amount_minor": 65000, "currency": "RUB"}),
        (
            "amount",
            "20$ раз в год 16.12",
            {
                "amount_minor": 2000,
                "currency": "USD",
                # The price after a promo was in the old currency.
                "promo_after_amount_minor": None,
                "billing_period": "yearly",
                "remind_days": [7, 2, 0],
                "needs_period": False,
                "next_billing_date": "2026-12-16",
                "anchor_day": 16,
            },
        ),
        ("date", "16", {"next_billing_date": "2026-12-16", "anchor_day": 16}),
        ("date", "5.12", {"next_billing_date": "2026-12-05", "anchor_day": 5}),
        ("name", "Т-Банк", {"name": "Т-Банк"}),
        ("method", "Visa  4029", {"payment_method": "Visa 4029"}),
        ("method", "нет", {"payment_method": ""}),
        ("note", "Не нужно.", {"note": ""}),
        ("promo", "16 февраля", {"pending_promo_date": "2027-02-16"}),
        ("promo", "-", {"promo_end_date": None, "promo_after_amount_minor": None}),
        (
            "promo_amount",
            "900",
            {"promo_end_date": "2027-02-16", "promo_after_amount_minor": 90000},
        ),
        (
            "promo_amount",
            "не знаю",
            {"promo_end_date": "2027-02-16", "promo_after_amount_minor": None},
        ),
        ("reminders", "за неделю и за день", {"remind_days": [7, 1], "custom_reminders": True}),
        ("reminders", "не напоминать", {"remind_days": [], "custom_reminders": True}),
    ],
)
def test_answer_changes_the_payment(field, raw, changes):
    assert answer(field, raw) == (changes, "")


def test_new_period_keeps_reminders_chosen_by_hand():
    changes, _ = answer("period", "раз в год")
    assert changes["remind_days"] == [7, 2, 0]
    changes, _ = answer("period", "раз в год", custom_reminders=True, remind_days=[5])
    assert (changes["billing_period"], changes["remind_days"]) == ("yearly", [5])


@pytest.mark.parametrize(
    ("field", "raw", "problem"),
    [
        ("amount", "хз", "Не понял «хз»."),
        ("date", "31 апреля", "Не понял «31 апреля»."),
        ("date", "<b>", "Не понял «&lt;b&gt;»."),
        ("period", "иногда", "Не понял «иногда»."),
        ("method", "180 дней", "Похоже на период."),
        ("method", "к" * 81, "Не понял «"),
        ("name", "и" * 81, "Слишком длинно."),
        ("note", "и" * 201, "Слишком длинно."),
        ("promo", "1 декабря", "Эта дата уже прошла."),
        ("promo_amount", "10$", "Нужна цена в RUB."),
        ("reminders", "когда-нибудь", "Не понял «когда-нибудь»."),
    ],
)
def test_wrong_answer_says_what_is_wrong(field, raw, problem):
    changes, error = answer(field, raw)
    assert not changes and error.startswith(f"<b>{problem}")
