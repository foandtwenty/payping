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
