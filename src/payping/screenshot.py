"""Conservative extraction of draft fields from screenshots."""
from __future__ import annotations

import asyncio
import os
import re
from datetime import date
from typing import Any

from payping.parsing import (
    MONTH_NAMES_RU,
    parse_amount_and_currency,
    parse_date_input,
    parse_period_input,
)

MAX_PHOTO_BYTES = 4 * 1024 * 1024
_AMOUNT = re.compile(
    r"(?<![\d.,])\d+(?:[ \u00a0]\d{3})*(?:[.,]\d{1,2})?\s*(?:₽|€|\$|₸|[PР]|руб(?:\.|лей)?|RUB|USD|EUR|KZT)(?!\w)",
    re.IGNORECASE,
)
_DATE = re.compile(
    r"\b(?:спишется|следующ\w*\s+(?:списание|платёж|платеж|оплата)?|продлится)"
    r"\s*[:·–-]?\s*(\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?"
    rf"|\d{{1,2}}\s+(?:{'|'.join(sorted(MONTH_NAMES_RU, key=len, reverse=True))})(?:\s+\d{{4}})?\b)",
    re.IGNORECASE,
)
_PERIOD = re.compile(
    r"\b(?:раз\s+в|каждые|каждый|каждую)\s+(?:\d{1,4}\s*)?"
    r"(?:дней|день|дня|дн|недел\w*|месяц\w*|мес|год\w*|лет)\b"
    r"|\bежемесячно\b|\bежегодно\b|\bеженедельно\b|\(\+\s*\d{1,4}\s*(?:дн\.?|дней)\)",
    re.IGNORECASE,
)
_HISTORY_ROW = re.compile(
    r"\bоплачен\w*[^\d\n]{0,8}\d{1,2}\.\d{1,2}\.\d{2,4}\s+(\d{1,2}\.\d{1,2}\.\d{2,4})\s*\(\+",
    re.IGNORECASE,
)


async def recognize_photo(image: bytes) -> str:
    process = await asyncio.create_subprocess_exec(
        "tesseract", "stdin", "stdout", "-l", "rus+eng", "--psm", "6",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env={"PATH": os.environ.get("PATH", os.defpath), "OMP_THREAD_LIMIT": "1"},
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(image), timeout=15)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return output.decode(errors="replace") if process.returncode == 0 else ""


def screenshot_fields(text: str, today: date, caption: str = "") -> dict[str, Any]:
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    if not lines:
        return {}
    # Use a single explicitly dated paid row from a billing history table.
    history = [
        (parsed[0], line)
        for line in lines
        if (match := _HISTORY_ROW.search(line))
        and (parsed := parse_date_input(match[1], today))
        and parsed[0] >= today
    ]
    fields: dict[str, Any] = {}
    if history:
        due, evidence = max(history)
        fields.update(next_billing_date=due.isoformat(), anchor_day=due.day)
    else:
        evidence = "\n".join(lines)
        dates = {
            parsed for match in _DATE.finditer(evidence)
            if (parsed := parse_date_input(match[1], today)) and parsed[0] >= today
        }
        if len(dates) == 1:
            due, anchor = dates.pop()
            fields.update(next_billing_date=due.isoformat(), anchor_day=anchor)
    amount_evidence = evidence
    if not history and fields.get("next_billing_date"):
        for index, line in enumerate(lines):
            if _DATE.search(line):
                nearby = lines[max(0, index - 2) : index + 1]
                candidate = next((line for line in reversed(nearby) if _AMOUNT.search(line)), "")
                if candidate:
                    amount_evidence = candidate
                break
    amounts = {
        parsed for match in _AMOUNT.finditer(amount_evidence)
        if (parsed := parse_amount_and_currency(re.sub(r"[PР]$", "₽", match[0], flags=re.IGNORECASE)))
        and parsed[1]
    }
    if len(amounts) == 1:
        fields["amount_minor"], fields["currency"] = amounts.pop()
    periods = {
        period for match in _PERIOD.finditer(evidence)
        if (period := parse_period_input(match[0].strip("()+ ")))
    }
    if len(periods) == 1:
        fields["billing_period"] = periods.pop()

    name = " ".join(caption.split())
    if not name and not history and fields:
        first_line = lines[0].split("©", 1)[0].strip(" ✓✔")
        if (
            not re.search(r"счета|баланс|история|мои подписки|автопродлен", first_line, re.IGNORECASE)
            and not _AMOUNT.search(first_line)
            and re.search(r"[а-яёa-z]", first_line, re.IGNORECASE)
        ):
            name = first_line
    if name and len(name) <= 80:
        fields["name"] = name
    return fields
