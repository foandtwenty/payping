from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import aiohttp

from payping.dates import add_months, advance_billing_date, roll_forward_to_date
from payping.models import (
    FxRatesSnapshot,
    Subscription,
    TotalsReport,
    UpcomingBucket,
    period_spec,
    validated_rates,
)
from payping.parsing import parse_payment_method

if TYPE_CHECKING:
    from payping.db import Database

logger = logging.getLogger(__name__)

FX_API_URL = "https://open.er-api.com/v6/latest/USD"
FX_CACHE_TTL = timedelta(hours=24)
# New rates are loaded this long before the old ones expire, so that nobody waits for them.
FX_REFRESH_AHEAD = timedelta(hours=1)

# Approximate offline fallback rates relative to 1 USD (used only if live fetch fails and cache is empty).
FALLBACK_USD_RATES: dict[str, float] = {
    "USD": 1.0,
    "EUR": 0.92,
    "RUB": 95.0,
    "KZT": 500.0,
    "BYN": 3.25,
    "RSD": 108.0,
    "TRY": 36.0,
    "GBP": 0.79,
    "UAH": 41.5,
    "AED": 3.67,
    "GEL": 2.75,
    "AMD": 395.0,
    "CNY": 7.25,
}


class FxRatesService:
    def __init__(self, db: Database) -> None:
        self._db = db
        self._lock = asyncio.Lock()
        self._retry_after = datetime.min.replace(tzinfo=UTC)
        self._memory_cache: FxRatesSnapshot | None = None

    async def get_rates(self) -> FxRatesSnapshot:
        # Without the lock, which is held while new rates are loading.
        return self._usable(FX_CACHE_TTL) or await self._refresh(FX_CACHE_TTL)

    async def refresh_ahead(self) -> None:
        """Load new rates in the background if the current ones are in use and expire soon."""
        if self._memory_cache is not None:
            await self._refresh(FX_CACHE_TTL - FX_REFRESH_AHEAD)

    def _usable(self, max_age: timedelta) -> FxRatesSnapshot | None:
        now, rates = datetime.now(UTC), self._memory_cache
        if rates is None:
            return None
        fresh = not rates.is_fallback and now - rates.fetched_at_utc < max_age
        return rates if fresh or now < self._retry_after else None

    async def _refresh(self, max_age: timedelta) -> FxRatesSnapshot:
        async with self._lock:
            return self._usable(max_age) or await self._load(max_age)

    async def _load(self, max_age: timedelta) -> FxRatesSnapshot:
        now = datetime.now(UTC)
        cached = await self._db.get_fx_rates("USD")
        if cached and now - cached.fetched_at_utc < max_age:
            self._memory_cache = cached
            return cached

        fetched = await self._fetch_live_rates()
        if fetched is not None:
            await self._db.save_fx_rates(fetched)
            self._memory_cache = fetched
            return fetched

        self._retry_after = now + timedelta(minutes=5)
        self._memory_cache = cached or FxRatesSnapshot(
            base="USD",
            rates=dict(FALLBACK_USD_RATES),
            fetched_at_utc=now,
            is_fallback=True,
        )
        return self._memory_cache

    async def _fetch_live_rates(self) -> FxRatesSnapshot | None:
        timeout = aiohttp.ClientTimeout(total=5)
        try:
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.get(FX_API_URL) as resp,
            ):
                if resp.status != 200:
                    logger.warning("FX API returned status %s", resp.status)
                    return None
                payload = await resp.json()
                if not isinstance(payload, dict) or payload.get("base_code", "USD") != "USD":
                    return None
                rates = validated_rates(payload.get("rates"), "USD")
                if rates is None:
                    return None
                return FxRatesSnapshot(
                    base="USD",
                    rates=rates,
                    fetched_at_utc=datetime.now(UTC),
                    is_fallback=False,
                )
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            logger.warning("Failed to fetch live FX rates: %s", exc)
            return None


def convert_minor(
    amount_minor: int,
    from_currency: str,
    to_currency: str,
    rates: dict[str, float],
) -> int | None:
    src = from_currency.upper()
    dst = to_currency.upper()
    if src == dst:
        return amount_minor
    src_rate = rates.get(src)
    dst_rate = rates.get(dst)
    if not src_rate or not dst_rate:
        return None
    usd_value = amount_minor / src_rate
    converted = usd_value * dst_rate
    return round(converted) if math.isfinite(converted) else None


def yearly_equivalent_minor(amount_minor: int, period: str) -> int:
    spec = period_spec(period)
    if spec is None:
        return 0
    count, unit = spec
    if unit == "days":
        return round(amount_minor * 365 / count)
    if unit == "weeks":
        return round(amount_minor * 52 / count)
    if unit == "months":
        return round(amount_minor * 12 / count)
    return round(amount_minor / count)


def billing_occurrences(sub: Subscription, start: date, end: date) -> Iterator[date]:
    """Yield due dates in the inclusive range."""
    due = sub.next_billing_date
    if due < start:
        due = roll_forward_to_date(due, sub.billing_period, sub.anchor_day, start)
    while start <= due <= end:
        yield due
        following = advance_billing_date(due, sub.billing_period, sub.anchor_day)
        if following <= due:
            return
        due = following


def scheduled_payments(
    subs: list[Subscription], today: date, end: date
) -> list[tuple[date, Subscription]]:
    return sorted(
        (
            (due, sub)
            for sub in subs
            if not sub.is_paused and not (sub.requires_confirmation and sub.next_billing_date < today)
            for due in billing_occurrences(sub, today, end)
        ),
        key=lambda item: (item[0], item[1].id),
    )


def month_end_summary(
    subs: list[Subscription],
    base_currency: str,
    today: date,
    fx: FxRatesSnapshot | None,
) -> tuple[list[tuple[date, Subscription]], int | None, bool]:
    """Return (scheduled_until_month_end, total_in_base_or_none, needs_conversion)."""
    end = add_months(today.replace(day=1), 1, 1) - timedelta(days=1)
    scheduled = scheduled_payments(subs, today, end)
    if not scheduled:
        return [], 0, False
    amounts: dict[str, int] = defaultdict(int)
    for due, sub in scheduled:
        amounts[sub.currency] += sub.amount_on(due)
    needs_conversion = any(currency != base_currency for currency in amounts)
    rates = fx.rates if fx else {}
    converted = [
        convert_minor(amount, currency, base_currency, rates)
        for currency, amount in amounts.items()
    ]
    if None in converted:
        return scheduled, None, needs_conversion
    total = sum(value for value in converted if value is not None)
    return scheduled, total, needs_conversion


def _accumulate_upcoming(
    sub: Subscription,
    today: date,
    horizon_days: int,
    bucket: UpcomingBucket,
) -> None:
    end_date = today + timedelta(days=horizon_days - 1)
    for due in billing_occurrences(sub, today, end_date):
        bucket.count += 1
        bucket.by_currency[sub.currency] = (
            bucket.by_currency.get(sub.currency, 0) + sub.amount_on(due)
        )


def compute_totals(
    subs: list[Subscription],
    base_currency: str,
    today: date,
    fx: FxRatesSnapshot | None,
) -> TotalsReport:
    yearly_by_currency: dict[str, int] = defaultdict(int)
    upcoming_7d = UpcomingBucket()
    upcoming_30d = UpcomingBucket()
    method_labels: dict[str, str] = {}
    method_totals: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    active_recurring_count = 0
    paused_count = 0
    once_count = 0

    for sub in subs:
        if sub.is_paused:
            paused_count += not sub.is_settled
            continue

        if not (sub.requires_confirmation and sub.next_billing_date < today):
            _accumulate_upcoming(sub, today, 7, upcoming_7d)
            _accumulate_upcoming(sub, today, 30, upcoming_30d)

        if not sub.is_recurring:
            once_count += 1
            continue

        active_recurring_count += 1
        y_minor = yearly_equivalent_minor(sub.amount_on(today), sub.billing_period)
        yearly_by_currency[sub.currency] += y_minor

        method = parse_payment_method(sub.payment_method)
        if method:
            key = method.casefold()
            method_labels.setdefault(key, method)
            method_totals[key][sub.currency] += y_minor

    monthly_by_currency = {cur: round(value / 12) for cur, value in yearly_by_currency.items()}
    rates = fx.rates if fx else {}
    converted_yearly = {
        cur: convert_minor(value, cur, base_currency, rates)
        for cur, value in yearly_by_currency.items()
    }
    unconverted = sorted(cur for cur, value in converted_yearly.items() if value is None)
    total_base_yearly = (
        None if unconverted else sum(value for value in converted_yearly.values() if value is not None)
    )
    total_base_monthly = None if total_base_yearly is None else round(total_base_yearly / 12)

    by_payment_method = {}
    monthly_base_by_payment_method = {}
    for key in sorted(method_totals):
        label = method_labels[key]
        yearly = method_totals[key]
        by_payment_method[label] = {cur: round(value / 12) for cur, value in sorted(yearly.items())}
        converted = [convert_minor(value, cur, base_currency, rates) for cur, value in yearly.items()]
        yearly_base = sum(value for value in converted if value is not None)
        monthly_base_by_payment_method[label] = None if None in converted else round(yearly_base / 12)

    return TotalsReport(
        active_recurring_count=active_recurring_count,
        paused_count=paused_count,
        once_count=once_count,
        base_currency=base_currency,
        monthly_by_currency=dict(sorted(monthly_by_currency.items())),
        yearly_by_currency=dict(sorted(yearly_by_currency.items())),
        total_base_monthly=total_base_monthly,
        total_base_yearly=total_base_yearly,
        unconverted_currencies=unconverted,
        upcoming_7d=upcoming_7d,
        upcoming_30d=upcoming_30d,
        by_payment_method=by_payment_method,
        monthly_base_by_payment_method=monthly_base_by_payment_method,
        rates_date=fx.fetched_at_utc.date() if fx else None,
        rates_is_fallback=fx.is_fallback if fx else False,
    )
