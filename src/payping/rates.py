from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import aiohttp

from payping.dates import advance_billing_date, roll_forward_to_date
from payping.models import (
    BillingPeriod,
    FxRatesSnapshot,
    Subscription,
    TotalsReport,
    UpcomingBucket,
    validated_rates,
)

if TYPE_CHECKING:
    from payping.db import Database

logger = logging.getLogger(__name__)

FX_API_URL = "https://open.er-api.com/v6/latest/USD"
FX_CACHE_TTL = timedelta(hours=24)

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
        async with self._lock:
            return await self._refresh()

    async def _refresh(self) -> FxRatesSnapshot:
        now = datetime.now(UTC)
        if self._memory_cache and (
            now < self._retry_after
            or (
                not self._memory_cache.is_fallback
                and now - self._memory_cache.fetched_at_utc < FX_CACHE_TTL
            )
        ):
            return self._memory_cache

        cached = await self._db.get_fx_rates("USD")
        if cached and (now - cached.fetched_at_utc) < FX_CACHE_TTL:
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
        timeout = aiohttp.ClientTimeout(total=8)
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
    if period == BillingPeriod.MONTHLY:
        return amount_minor * 12
    if period == BillingPeriod.QUARTERLY:
        return amount_minor * 4
    if period == BillingPeriod.YEARLY:
        return amount_minor
    if period == BillingPeriod.WEEKLY:
        return amount_minor * 52
    if period == BillingPeriod.EVERY_30D:
        return round(amount_minor * 365 / 30)
    if period == BillingPeriod.EVERY_28D:
        return round(amount_minor * 365 / 28)
    return 0


def _accumulate_upcoming(
    sub: Subscription,
    today: date,
    horizon_days: int,
    bucket: UpcomingBucket,
) -> None:
    end_date = today + timedelta(days=horizon_days - 1)
    cur = sub.next_billing_date
    if cur < today:
        cur = roll_forward_to_date(cur, sub.billing_period, sub.anchor_day, today)
    if not sub.is_recurring:
        if today <= cur <= end_date:
            bucket.count += 1
            bucket.by_currency[sub.currency] = (
                bucket.by_currency.get(sub.currency, 0) + sub.amount_minor
            )
        return
    guard = 0
    while cur <= end_date and guard < 60:
        if cur >= today:
            bucket.count += 1
            bucket.by_currency[sub.currency] = (
                bucket.by_currency.get(sub.currency, 0) + sub.amount_minor
            )
        following = advance_billing_date(cur, sub.billing_period, sub.anchor_day)
        if following <= cur:
            break
        cur = following
        guard += 1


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
            paused_count += 1
            continue

        _accumulate_upcoming(sub, today, 7, upcoming_7d)
        _accumulate_upcoming(sub, today, 30, upcoming_30d)

        if not sub.is_recurring:
            once_count += 1
            continue

        active_recurring_count += 1
        y_minor = yearly_equivalent_minor(sub.amount_minor, sub.billing_period)
        yearly_by_currency[sub.currency] += y_minor

        if sub.payment_method.strip():
            key = sub.payment_method.strip().lower()
            method_labels.setdefault(key, sub.payment_method.strip())
            method_totals[key][sub.currency] += y_minor

    monthly_by_currency = {cur: round(value / 12) for cur, value in yearly_by_currency.items()}
    unconverted: list[str] = []
    total_base_yearly: int | None = None
    total_base_monthly: int | None = None

    if yearly_by_currency:
        if len(yearly_by_currency) == 1 and base_currency in yearly_by_currency:
            total_base_yearly = yearly_by_currency[base_currency]
            total_base_monthly = round(total_base_yearly / 12)
        elif fx is not None:
            acc_yearly = 0
            for cur, y_amount in yearly_by_currency.items():
                conv = convert_minor(y_amount, cur, base_currency, fx.rates)
                if conv is None:
                    unconverted.append(cur)
                else:
                    acc_yearly += conv
            if not unconverted:
                total_base_yearly = acc_yearly
                total_base_monthly = round(acc_yearly / 12)
    else:
        total_base_yearly = 0
        total_base_monthly = 0

    by_payment_method = {
        method_labels[k]: {cur: round(value / 12) for cur, value in sorted(v.items())}
        for k, v in method_totals.items()
    }

    return TotalsReport(
        active_recurring_count=active_recurring_count,
        paused_count=paused_count,
        once_count=once_count,
        base_currency=base_currency,
        monthly_by_currency=dict(sorted(monthly_by_currency.items())),
        yearly_by_currency=dict(sorted(yearly_by_currency.items())),
        total_base_monthly=total_base_monthly,
        total_base_yearly=total_base_yearly,
        unconverted_currencies=sorted(unconverted),
        upcoming_7d=upcoming_7d,
        upcoming_30d=upcoming_30d,
        by_payment_method=by_payment_method,
        rates_date=fx.fetched_at_utc.date() if fx else None,
        rates_is_fallback=fx.is_fallback if fx else False,
    )
