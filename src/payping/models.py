from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum


class BillingPeriod(StrEnum):
    MONTHLY = "monthly"
    EVERY_30D = "every_30d"
    EVERY_28D = "every_28d"
    WEEKLY = "weekly"
    QUARTERLY = "quarterly"
    YEARLY = "yearly"
    ONCE = "once"


PERIOD_LABELS: dict[str, str] = {
    BillingPeriod.MONTHLY: "Каждый месяц",
    BillingPeriod.EVERY_30D: "Раз в 30 дней",
    BillingPeriod.EVERY_28D: "Раз в 28 дней",
    BillingPeriod.WEEKLY: "Каждую неделю",
    BillingPeriod.QUARTERLY: "Раз в 3 месяца",
    BillingPeriod.YEARLY: "Раз в год",
    BillingPeriod.ONCE: "Разовый платёж",
}

PERIOD_SHORT_LABELS: dict[str, str] = {
    BillingPeriod.MONTHLY: "мес",
    BillingPeriod.EVERY_30D: "30 дн.",
    BillingPeriod.EVERY_28D: "28 дн.",
    BillingPeriod.WEEKLY: "нед",
    BillingPeriod.QUARTERLY: "3 мес",
    BillingPeriod.YEARLY: "год",
    BillingPeriod.ONCE: "разово",
}

CURRENCIES: dict[str, str] = {
    "RUB": "₽",
    "USD": "$",
    "EUR": "€",
    "KZT": "₸",
    "BYN": "BYN",
    "RSD": "RSD",
    "TRY": "₺",
    "GBP": "£",
    "UAH": "₴",
    "AED": "AED",
    "GEL": "₾",
    "AMD": "֏",
    "CNY": "¥",
}

POPULAR_CURRENCIES: tuple[str, ...] = ("RUB", "USD", "EUR", "KZT", "BYN", "RSD", "TRY", "GBP")

SERVICE_PRESETS: tuple[tuple[str, str], ...] = (
    ("ChatGPT", "ChatGPT"),
    ("Claude", "Claude"),
    ("Gemini / Google One", "Google One"),
    ("Spotify", "Spotify"),
    ("iCloud", "iCloud"),
    ("YouTube Premium", "YouTube Premium"),
    ("Telegram Premium", "Telegram Premium"),
    ("Яндекс Плюс", "Яндекс Плюс"),
    ("Мобильная связь", "Мобильная связь"),
    ("Домашний интернет", "Домашний интернет"),
    ("Сервер / VPS", "VPS-сервер"),
    ("Домен", "Домен"),
)

TIMEZONE_PRESETS: tuple[tuple[str, str], ...] = (
    ("Москва (UTC+3)", "Europe/Moscow"),
    ("Минск (UTC+3)", "Europe/Minsk"),
    ("Алматы / Астана (UTC+5)", "Asia/Almaty"),
    ("Белград / Берлин", "Europe/Belgrade"),
    ("Тбилиси / Ереван (UTC+4)", "Asia/Tbilisi"),
    ("Дубай (UTC+4)", "Asia/Dubai"),
    ("Екатеринбург (UTC+5)", "Asia/Yekaterinburg"),
    ("Новосибирск (UTC+7)", "Asia/Novosibirsk"),
    ("Владивосток (UTC+10)", "Asia/Vladivostok"),
    ("Лондон", "Europe/London"),
    ("Нью-Йорк", "America/New_York"),
)


def currency_symbol(code: str) -> str:
    return CURRENCIES.get(code.upper(), code.upper())


def format_money(amount_minor: int, currency: str) -> str:
    """Format integer minor units (x100) nicely for Russian UI, e.g. 2000 -> '20 $'."""
    negative = amount_minor < 0
    abs_minor = abs(amount_minor)
    whole, frac = divmod(abs_minor, 100)
    whole_str = f"{whole:,}".replace(",", "\u00a0")
    if frac == 0:
        num = whole_str
    else:
        num = f"{whole_str}.{frac:02d}".rstrip("0").rstrip(".")
        if "." in num and len(num.split(".")[1]) == 1 and currency.upper() in {"USD", "EUR", "GBP"}:
            num = f"{whole_str}.{frac:02d}"
    sign = "-" if negative else ""
    return f"{sign}{num}\u00a0{currency_symbol(currency)}"


def default_remind_days(period: str) -> list[int]:
    if period in {BillingPeriod.YEARLY, BillingPeriod.QUARTERLY}:
        return [7, 2, 0]
    return [2, 0]


@dataclass(slots=True)
class Space:
    chat_id: int
    chat_type: str
    title: str
    thread_id: int | None
    timezone: str
    reminder_hour: int
    reminder_minute: int
    base_currency: str
    group_edit_policy: str
    is_active: bool
    invite_token: str
    created_at: str
    updated_at: str

    @property
    def is_group(self) -> bool:
        return self.chat_type in {"group", "supergroup"}


@dataclass(slots=True)
class Subscription:
    id: int
    chat_id: int
    created_by_user_id: int
    created_by_name: str
    name: str
    amount_minor: int
    currency: str
    billing_period: str
    next_billing_date: date
    anchor_day: int
    remind_days: list[int]
    payment_method: str
    note: str
    promo_end_date: date | None
    promo_after_amount_minor: int | None
    is_paused: bool
    created_at: str
    updated_at: str

    @property
    def is_recurring(self) -> bool:
        return self.billing_period != BillingPeriod.ONCE

@dataclass(slots=True)
class SnoozedReminder:
    id: int
    subscription_id: int
    chat_id: int
    fire_at_utc: datetime
    fired: bool


def validated_rates(raw: object, base: str) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    rates = {
        code.upper(): float(rate)
        for code, rate in raw.items()
        if isinstance(code, str) and type(rate) in (int, float) and 0 < rate <= sys.float_info.max
    }
    return rates if rates.get(base.upper()) == 1 else None


@dataclass(slots=True)
class FxRatesSnapshot:
    base: str
    rates: dict[str, float]
    fetched_at_utc: datetime
    is_fallback: bool = False


@dataclass(slots=True)
class UpcomingBucket:
    count: int = 0
    by_currency: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class TotalsReport:
    active_recurring_count: int
    paused_count: int
    once_count: int
    base_currency: str
    monthly_by_currency: dict[str, int]
    yearly_by_currency: dict[str, int]
    total_base_monthly: int | None
    total_base_yearly: int | None
    unconverted_currencies: list[str]
    upcoming_7d: UpcomingBucket
    upcoming_30d: UpcomingBucket
    by_payment_method: dict[str, dict[str, int]]
    rates_date: date | None
    rates_is_fallback: bool
