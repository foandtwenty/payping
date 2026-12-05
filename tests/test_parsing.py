from __future__ import annotations

from datetime import date

from payping.models import BillingPeriod
from payping.parsing import (
    parse_amount_and_currency,
    parse_date_input,
    parse_quick_add,
    parse_remind_days,
)


def test_parse_amount_and_currency() -> None:
    assert parse_amount_and_currency("20 $") == (2000, "USD")
    assert parse_amount_and_currency("$7.49") == (749, "USD")
    assert parse_amount_and_currency("7,49$") == (749, "USD")
    assert parse_amount_and_currency("990 ₸") == (99000, "KZT")
    assert parse_amount_and_currency("990 тенге") == (99000, "KZT")
    assert parse_amount_and_currency("1 200,50 руб") == (120050, "RUB")
    assert parse_amount_and_currency("€4.30") == (430, "EUR")
    assert parse_amount_and_currency("650") == (65000, None)
    assert parse_amount_and_currency("0") is None
    assert parse_amount_and_currency("-10$") is None
    assert parse_amount_and_currency("abc") is None


def test_parse_date_input() -> None:
    today = date(2026, 12, 5)
    assert parse_date_input("сегодня", today) == (date(2026, 12, 5), 5)
    assert parse_date_input("завтра", today) == (date(2026, 12, 6), 6)
    assert parse_date_input("16", today) == (date(2026, 12, 16), 16)
    assert parse_date_input("16-го", today) == (date(2026, 12, 16), 16)
    assert parse_date_input("3", today) == (date(2027, 1, 3), 3)
    assert parse_date_input("16.12", today) == (date(2026, 12, 16), 16)
    assert parse_date_input("10.01", today) == (date(2027, 1, 10), 10)
    assert parse_date_input("16 декабря", today) == (date(2026, 12, 16), 16)
    assert parse_date_input("19 ноября 2027", today) == (date(2027, 11, 19), 19)
    assert parse_date_input("19.11.2027", today) == (date(2027, 11, 19), 19)
    assert parse_date_input("2027-11-19", today) == (date(2027, 11, 19), 19)
    assert parse_date_input("32 декабря", today) is None


def test_parse_remind_days() -> None:
    assert parse_remind_days("7, 2, 0") == [7, 2, 0]
    assert parse_remind_days("0 3 3") == [3, 0]
    assert parse_remind_days("400") is None
    assert parse_remind_days("abc") is None


def test_parse_quick_add() -> None:
    today = date(2026, 12, 5)

    d1 = parse_quick_add("ChatGPT 20$ 16", today, "RUB")
    assert d1 is not None
    assert d1.name == "ChatGPT"
    assert d1.amount_minor == 2000
    assert d1.currency == "USD"
    assert d1.next_billing_date == date(2026, 12, 16)
    assert d1.billing_period == BillingPeriod.MONTHLY

    d2 = parse_quick_add("Spotify Duo 7.49$ 18.12 Visa 1234", today, "RUB")
    assert d2 is not None
    assert d2.name == "Spotify Duo"
    assert d2.amount_minor == 749
    assert d2.currency == "USD"
    assert d2.next_billing_date == date(2026, 12, 18)
    assert d2.payment_method == "Visa 1234"

    d3 = parse_quick_add("Домен example.org 11.84 USD 19.11.2027 год", today, "RUB")
    assert d3 is not None
    assert d3.name == "Домен example.org"
    assert d3.amount_minor == 1184
    assert d3.currency == "USD"
    assert d3.billing_period == BillingPeriod.YEARLY
    assert d3.next_billing_date == date(2027, 11, 19)
    assert d3.remind_days == [7, 2, 0]

    d4 = parse_quick_add("МТС 750 25 30д", today, "RUB")
    assert d4 is not None
    assert d4.name == "МТС"
    assert d4.amount_minor == 75000
    assert d4.currency == "RUB"
    assert d4.billing_period == BillingPeriod.EVERY_30D
    assert d4.next_billing_date == date(2026, 12, 25)


def test_explicit_calendar_dates_and_february_29():
    today = date(2026, 12, 5)
    for value in ("31.04", "31 апреля", "30 февраля", "29.02.2027", "01.03.025"):
        assert parse_date_input(value, today) is None
    assert parse_date_input("29 февраля", today) == (date(2028, 2, 29), 29)
    assert parse_date_input("31", date(2027, 2, 15)) == (date(2027, 2, 28), 31)


def test_quick_add_grouped_amounts_and_numbers_in_name():
    today = date(2026, 12, 5)
    draft = parse_quick_add("Дом 1 200,50 руб 16 декабря Visa", today, "USD")
    assert (draft.name, draft.amount_minor, draft.currency, draft.payment_method) == (
        "Дом",
        120050,
        "RUB",
        "Visa",
    )
    draft = parse_quick_add("Microsoft 365 20 16", today, "RUB")
    assert (draft.name, draft.amount_minor) == ("Microsoft 365", 2000)
    assert parse_quick_add("Дом 20$ 31 апреля", today, "USD") is None
    assert parse_quick_add("Дом 20$ 29 февраля 2027", today, "USD") is None


def test_bounded_numeric_inputs():
    assert parse_amount_and_currency("100000000 ₽") == (10000000000, "RUB")
    for value in ("1" * 5000, "100000000.01", "-1", "1.999", "1 USD EUR"):
        assert parse_amount_and_currency(value) is None
    for value in ("²", "9" * 5000, "-1", "0 1 2 3 4 5 6"):
        assert parse_remind_days(value) is None


def test_custom_periods_in_quick_add_and_manual_input():
    from payping.parsing import parse_period_input

    today = date(2026, 12, 5)
    for value, expected in {
        "180д": "every:180:days",
        "каждые 3 дня": "every:3:days",
        "2 недели": "every:2:weeks",
        "6 месяцев": "every:6:months",
        "2 года": "every:2:years",
        "28 дней": BillingPeriod.EVERY_28D,
        "полгода": "every:6:months",
    }.items():
        assert parse_period_input(value) == expected
        draft = parse_quick_add(f"Платёж 990₽ 21 декабря {value} Visa", today, "RUB")
        assert draft is not None
        assert draft.billing_period == expected
        assert draft.payment_method == "Visa"
        assert draft.next_billing_date == date(2026, 12, 21)
    for value in ("0 дней", "3651д", "10000д", "11 лет"):
        assert parse_period_input(value) is None
        assert parse_quick_add(f"Платёж 990₽ 21.12 {value}", today, "RUB") is None


def test_quick_add_keeps_period_and_payment_method_separate():
    today = date(2026, 12, 5)
    prefix = "StealthSurf VPN 990₽ 21.12"
    draft = parse_quick_add(f"{prefix} 180д | Visa   4029 (BY)", today, "RUB")
    assert draft is not None
    assert (draft.billing_period, draft.payment_method) == ("every:180:days", "Visa 4029 (BY)")
    for rest in ("| 180д", "мес 180д", "Visa 0 дней", "0 дней | Visa"):
        assert parse_quick_add(f"{prefix} {rest}", today, "RUB") is None
