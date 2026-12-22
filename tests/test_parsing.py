from __future__ import annotations

from datetime import date

import pytest

from payping.models import BillingPeriod
from payping.parsing import (
    parse_amount_and_currency,
    parse_date_input,
    parse_price,
    parse_quick_add,
    parse_remind_days,
    parse_time_input,
    parse_when,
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
    for text, days in {
        "за 10 дней и в день оплаты": [10, 0],
        "за неделю, за 3 дня, за день": [7, 3, 1],
        "за две недели": [14],
        "за три дня": [3],
        "в день списания": [0],
        "накануне": [1],
    }.items():
        assert parse_remind_days(text) == days


def test_parse_time_input() -> None:
    for text, expected in {
        "9": (9, 0),
        "9:30": (9, 30),
        "9.30": (9, 30),
        "0930": (9, 30),
        "в 19": (19, 0),
        "9 утра": (9, 0),
        "9 вечера": (21, 0),
        "12 дня": (12, 0),
        "12 ночи": (0, 0),
        "18 часов": (18, 0),
    }.items():
        assert parse_time_input(text) == expected
    for text in ("24", "9:60", "утром", "", "1:2:3"):
        assert parse_time_input(text) is None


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
    # A mistyped date does not lose the rest of the payment.
    for wrong in ("31 апреля", "29 февраля 2027", "31.04", "45", "16 декабря 20266"):
        draft = parse_quick_add(f"Дом 20$ {wrong}", today, "RUB")
        assert (draft.name, draft.amount_minor, draft.currency) == ("Дом", 2000, "USD")
        assert draft.next_billing_date is None and draft.unclear == wrong


def test_bounded_numeric_inputs():
    assert parse_amount_and_currency("100000000 ₽") == (10000000000, "RUB")
    assert parse_amount_and_currency("1.999") == (199900, None)
    for value in ("1" * 5000, "100000000.01", "-1", "0.999", "1 USD EUR"):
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
        draft = parse_quick_add(f"Платёж 990₽ 21.12 {value}", today, "RUB")
        assert draft.billing_period == BillingPeriod.MONTHLY and draft.unclear == value


def test_quick_add_keeps_period_and_payment_method_separate():
    today = date(2026, 12, 5)
    prefix = "StealthSurf VPN 990₽ 21.12"
    draft = parse_quick_add(f"{prefix} 180д | Visa   4029 (BY)", today, "RUB")
    assert draft is not None
    assert (draft.billing_period, draft.payment_method) == ("every:180:days", "Visa 4029 (BY)")
    # A second or impossible period never ends up as the name of a card.
    for rest, method, unclear in (
        ("| 180д", "", "180д"),
        ("мес 180д", "", "180д"),
        ("Visa 0 дней", "Visa", "0 дней"),
        ("0 дней | Visa", "Visa", "0 дней"),
    ):
        draft = parse_quick_add(f"{prefix} {rest}", today, "RUB")
        assert (draft.payment_method, draft.unclear) == (method, unclear)
        assert draft.next_billing_date == date(2026, 12, 21)


@pytest.mark.parametrize(
    ("text", "name", "amount", "due", "period", "method"),
    [
        ("Netflix 799", "Netflix", "799 RUB", None, "monthly", ""),
        ("Netflix — 799 ₽, 16 декабря", "Netflix", "799 RUB", "2026-12-16", "monthly", ""),
        ("Netflix 799 руб/мес 16", "Netflix", "799 RUB", "2026-12-16", "monthly", ""),
        ("799р за Netflix 16 числа", "Netflix", "799 RUB", "2026-12-16", "monthly", ""),
        ("Аренда 5 января 50000", "Аренда", "50000 RUB", "2027-01-05", "monthly", ""),
        ("завтра интернет 600", "интернет", "600 RUB", "2026-12-06", "monthly", ""),
        ("Аренда 50 тыс. руб. 1 числа", "Аренда", "50000 RUB", "2027-01-01", "monthly", ""),
        ("Дом 50к 16", "Дом", "50000 RUB", "2026-12-16", "monthly", ""),
        ("Сервер $1,299.00 7", "Сервер", "1299 USD", "2026-12-07", "monthly", ""),
        ("Microsoft 365 699 12", "Microsoft 365", "699 RUB", "2026-12-12", "monthly", ""),
        ("iPhone 15 3000 12", "iPhone 15", "3000 RUB", "2026-12-12", "monthly", ""),
        ("Netflix 799 16 Visa 4029", "Netflix", "799 RUB", "2026-12-16", "monthly", "Visa 4029"),
        ("Netflix 799 Visa 4029 16", "Netflix", "799 RUB", "2026-12-16", "monthly", "Visa 4029"),
        ("Netflix 799 Visa 4029", "Netflix", "799 RUB", None, "monthly", "Visa 4029"),
        ("Интернет 600 в пятницу", "Интернет", "600 RUB", "2026-12-11", "monthly", ""),
        ("Ипотека 45 300 конец месяца", "Ипотека", "45300 RUB", "2026-12-31", "monthly", ""),
        ("Домен 1500 раз в год 19 ноября", "Домен", "1500 RUB", "2026-11-19", "yearly", ""),
        ("Плюс 4490₽ 25 год", "Плюс", "4490 RUB", "2026-12-25", "yearly", ""),
        ("Связь 750 25 числа каждые 30 дней", "Связь", "750 RUB", "2026-12-25", "every_30d", ""),
        ("Netflix 799 3 месяца 16", "Netflix", "799 RUB", "2026-12-16", "quarterly", ""),
        ("Подарок 5000 3 декабря разово", "Подарок", "5000 RUB", "2027-12-03", "once", ""),
        # A date that has just passed is the last charge: the card moves it forward.
        ("Netflix 799 3 декабря", "Netflix", "799 RUB", "2026-12-03", "monthly", ""),
        ("Netflix 799 3 марта", "Netflix", "799 RUB", "2027-03-03", "monthly", ""),
    ],
)
def test_quick_add_reads_plain_speech(text, name, amount, due, period, method):
    draft = parse_quick_add(text, date(2026, 12, 5), "RUB")
    assert draft is not None and not draft.unclear
    assert (draft.name, f"{draft.amount_minor / 100:g} {draft.currency}") == (name, amount)
    found = draft.next_billing_date and draft.next_billing_date.isoformat()
    assert (found, draft.billing_period, draft.payment_method) == (due, period, method)


@pytest.mark.parametrize(
    "text", ["привет", "Дом 2", "Кофе 5", "16.12 799", "123 799 16", "2026 год начался", "x" * 300]
)
def test_quick_add_refuses_what_is_not_a_payment(text):
    assert parse_quick_add(text, date(2026, 12, 5), "RUB") is None


def test_answers_about_price_and_date_may_say_more():
    today = date(2026, 12, 5)
    minor, currency, terms = parse_price("799 руб/мес, 16", today)
    assert (minor, currency) == (79900, "RUB")
    assert (terms.period, terms.when) == ("monthly", (date(2026, 12, 16), 16))
    minor, currency, terms = parse_price("20$", today)
    assert (minor, currency, terms.period, terms.when) == (2000, "USD", None, None)
    for text in ("799 хз", "Netflix 799", "", "799 31 апреля"):
        assert parse_price(text, today) is None

    terms = parse_when("16 числа каждого месяца", today)
    assert (terms.when, terms.period) == ((date(2026, 12, 16), 16), "monthly")
    # Only regular charges go on from a date that has just passed.
    assert parse_when("3 декабря", today).when == (date(2026, 12, 3), 3)
    assert parse_when("3 декабря", today, "once").when == (date(2027, 12, 3), 3)
    assert parse_when("28.12", date(2027, 1, 2)).when == (date(2026, 12, 28), 28)
    for text in ("как-нибудь", "каждый месяц", "31 апреля", "16 Visa"):
        assert parse_when(text, today) is None
