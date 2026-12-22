"""What a typed answer changes in a payment, for a new card and for a saved payment alike."""

from __future__ import annotations

from datetime import date
from typing import Any

from payping.dates import date_examples_ru
from payping.formatting import esc, format_misread
from payping.models import currency_symbol, default_remind_days
from payping.parsing import (
    AMOUNT_HINT,
    FUTURE_DATE_HINT,
    PAYMENT_METHOD_HINT,
    PERIOD_AS_METHOD_HINT,
    PERIOD_INPUT_HINT,
    REMIND_DAYS_HINT,
    PaymentTerms,
    parse_amount_and_currency,
    parse_date_input,
    parse_payment_method,
    parse_period_input,
    parse_price,
    parse_remind_days,
    parse_when,
)

# What people type when they mean «Убрать» or «Не знаю».
_NOTHING = {
    "-", "—", "нет", "убрать", "удалить", "не надо", "не нужно", "не знаю", "не напоминать",
    "выключить",
}


def period_changes(period: str, data: dict[str, Any]) -> dict[str, Any]:
    days = data["remind_days"] if data.get("custom_reminders") else default_remind_days(period)
    return {"billing_period": period, "remind_days": days, "needs_period": False}


def _terms_changes(terms: PaymentTerms, data: dict[str, Any]) -> dict[str, Any]:
    changes = period_changes(terms.period, data) if terms.period else {}
    if terms.when:
        due, anchor_day = terms.when
        changes |= {"next_billing_date": due.isoformat(), "anchor_day": anchor_day}
    return changes


def parse_answer(
    field: str, raw: str, data: dict[str, Any], today: date
) -> tuple[dict[str, Any], str]:
    """(changes, what to tell when the answer does not fit).

    ``data`` has the currency, the period and the reminders of the payment. A promo date is
    returned as ``pending_promo_date``: the price after it is the next question.
    """
    date_hint = f"Напиши дату, например {date_examples_ru(today)}."
    nothing = " ".join(raw.lower().split()).rstrip(".!") in _NOTHING
    if field == "period":
        period = parse_period_input(raw)
        if period is None:
            return {}, format_misread(raw, PERIOD_INPUT_HINT)
        return period_changes(period, data), ""
    if field == "method":
        method = "" if nothing else parse_payment_method(raw)
        if method is None:
            if parse_period_input(raw):
                return {}, format_misread(raw, PERIOD_AS_METHOD_HINT, "Похоже на период.")
            return {}, format_misread(raw, PAYMENT_METHOD_HINT)
        return {"payment_method": method}, ""
    if field in {"name", "note"}:
        limit = 200 if field == "note" else 80
        if len(raw) > limit:
            return {}, format_misread(raw, f"Уложись в {limit} символов.", "Слишком длинно.")
        return {field: "" if field == "note" and nothing else raw}, ""
    if field == "amount":
        price = parse_price(raw, today, data["billing_period"])
        if price is None:
            return {}, format_misread(raw, AMOUNT_HINT)
        minor, sign, terms = price
        changes: dict[str, Any] = {"amount_minor": minor, "currency": sign or data["currency"]}
        if changes["currency"] != data["currency"]:
            changes["promo_after_amount_minor"] = None
        return changes | _terms_changes(terms, data), ""
    if field == "promo_amount":
        after = None
        if not nothing:
            amount = parse_amount_and_currency(raw)
            if amount is None:
                return {}, format_misread(raw, AMOUNT_HINT)
            after, sign = amount
            if sign and sign != data["currency"]:
                currency = esc(currency_symbol(data["currency"]))
                hint = "Напиши только число, например <code>999</code>."
                return {}, format_misread(raw, hint, f"Нужна цена в {currency}.")
        return {
            "promo_end_date": data["pending_promo_date"],
            "promo_after_amount_minor": after,
        }, ""
    if field == "date":
        when = parse_when(raw, today, data["billing_period"])
        if when is None:
            return {}, format_misread(raw, date_hint)
        return _terms_changes(when, data), ""
    if field == "promo":
        if nothing:
            return {"promo_end_date": None, "promo_after_amount_minor": None}, ""
        picked = parse_date_input(raw, today, nearest=True)
        if picked is None:
            return {}, format_misread(raw, date_hint)
        if picked[0] < today:
            return {}, format_misread(raw, FUTURE_DATE_HINT, "Эта дата уже прошла.")
        return {"pending_promo_date": picked[0].isoformat()}, ""
    assert field == "reminders", field
    days = [] if nothing else parse_remind_days(raw)
    if days is None:
        return {}, format_misread(raw, REMIND_DAYS_HINT)
    return {"remind_days": days, "custom_reminders": True}, ""
