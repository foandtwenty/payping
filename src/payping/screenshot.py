"""Conservative extraction of payment drafts from screenshots."""
from __future__ import annotations

import asyncio
import calendar
import csv
import os
import re
from datetime import date
from io import BytesIO, StringIO
from typing import Any

from PIL import Image, ImageOps

from payping.parsing import (
    MONTH_NAMES_RU,
    parse_amount_and_currency,
    parse_date_input,
    parse_period_input,
)

MAX_PHOTO_BYTES = 4 * 1024 * 1024
_CURRENCY = r"₽|€|\$|₸|£|[PР]|руб(?:\.|лей)?|RUB|USD|EUR|KZT|GBP"
_NUMBER = (
    r"(?:\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?"
    r"|\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?"
    r"|\d+(?:[ \u00a0]\d{3})*(?:[.,]\d{1,2})?)"
)
_THOUSANDS = re.compile(r"(?<=\d)[.,](?=\d{3}(?:[.,]|\D|$))")
_AMOUNT = re.compile(
    rf"(?<![\w.,])(?:[$€£₽₸]\s*{_NUMBER}|{_NUMBER}\s*(?:{_CURRENCY}))(?!\w)",
    re.IGNORECASE,
)
_EN_MONTHS = {label.lower(): month for month in range(1, 13)
              for label in (calendar.month_name[month], calendar.month_abbr[month])}
_EN_MONTH = "|".join(sorted(_EN_MONTHS, key=len, reverse=True))
_RU_MONTH = "|".join(sorted(MONTH_NAMES_RU, key=len, reverse=True))
_EN_DATE = re.compile(
    rf"(?:(\d{{1,2}})\s+({_EN_MONTH})|({_EN_MONTH})\s+(\d{{1,2}}))(?:,?\s+(\d{{4}}))?",
    re.IGNORECASE,
)
_DATE_VALUE = (
    r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?"
    rf"|\d{{1,2}}\s+(?:{_RU_MONTH})(?:\s+\d{{4}})?\b|{_EN_DATE.pattern}"
)
_DUE_LABEL = (
    r"спишется|следующ\w*\s*(?:списание|плат[её]ж|оплата)?|продлится"
    r"|дата\s+(?:списания|продления|платежа)|к оплате до"
    r"|next\s+(?:billing(?:\s+date)?|payment|charge|renewal)|renews(?:\s+on)?|due(?:\s+(?:date|on))?"
)
_DATE = re.compile(rf"\b(?:{_DUE_LABEL})\s*[:·–-]?\s*(?P<value>{_DATE_VALUE})", re.IGNORECASE)
_DATE_ONLY = re.compile(rf"^(?P<value>{_DATE_VALUE})$", re.IGNORECASE)
_LABEL_ONLY = re.compile(rf"^(?:{_DUE_LABEL})\s*[:·–-]?$", re.IGNORECASE)
_PERIOD = re.compile(
    r"\b(?:раз\s+в|каждые|каждый|каждую|every)\s+(?:\d{1,4}\s*)?"
    r"(?:дней|день|дня|дн|недел\w*|месяц\w*|мес|год\w*|лет|days?|weeks?|months?|years?)\b"
    r"|\b(?:ежемесячно|ежегодно|еженедельно|monthly|yearly|annually|weekly)\b"
    r"|\(\+\s*\d{1,4}\s*(?:дн\.?|дней)\)",
    re.IGNORECASE,
)
_HISTORY_ROW = re.compile(
    r"\bоплачен\w*[^\d\n]{0,8}\d{1,2}\.\d{1,2}\.\d{2,4}\s+(\d{1,2}\.\d{1,2}\.\d{2,4})\s*\(\+",
    re.IGNORECASE,
)
_PRIMARY_AMOUNT = re.compile(
    r"\b(?:сумма (?:списания|платежа|продления)|к оплате|renewal price|amount due|next payment)\b",
    re.IGNORECASE,
)
_OTHER_AMOUNT = (
    (re.compile(r"пополн|top.up|add funds", re.IGNORECASE), "пополнение"),
    (re.compile(r"баланс|balance|доступно|available", re.IGNORECASE), "баланс"),
    (re.compile(r"в месяц|per month|monthly average", re.IGNORECASE), "в месяц"),
    (re.compile(r"скидк|discount|эконом|save\s", re.IGNORECASE), "скидка"),
)


def _spatial_lines(tsv: str) -> str:
    """Reassemble words on the same visual row, including columns in sparse layouts."""
    words = []
    for row in csv.DictReader(StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row.get("level") != "5" or not (row.get("text") or "").strip():
            continue
        try:
            top, left, height = (int(row[key]) for key in ("top", "left", "height"))
        except (KeyError, TypeError, ValueError):
            continue
        words.append((top + height / 2, left, height, row["text"]))
    lines = []
    for center, left, height, word in sorted(words):
        if not lines or center - lines[-1][0] > max(3, min(height, lines[-1][1]) * 0.4):
            lines.append((center, height, []))
        lines[-1][2].append((left, word))
    return "\n".join(" ".join(word for _, word in sorted(row)) for _, _, row in lines)


def prepare_retry_image(image: bytes) -> bytes:
    with Image.open(BytesIO(image)) as source:
        width, height = source.size
        if width * height > 8_000_000:
            return image
        gray = source.convert("L")
    gray = ImageOps.autocontrast(gray, cutoff=1)
    histogram = gray.histogram()
    if sum(histogram[:96]) > width * height / 2:
        gray = ImageOps.invert(gray)
    longest = max(width, height)
    if longest < 1800:
        scale = 1800 / longest
        gray = gray.resize((round(width * scale), round(height * scale)), Image.Resampling.LANCZOS)
    output = BytesIO()
    gray.save(output, format="PNG")
    return output.getvalue()


async def recognize_photo(image: bytes, *, sparse: bool = False) -> str:
    if sparse:
        try:
            image = await asyncio.to_thread(prepare_retry_image, image)
        except (OSError, Image.DecompressionBombError):
            return ""
    process = await asyncio.create_subprocess_exec(
        "tesseract", "stdin", "stdout", "-l", "rus+eng", "--psm",
        "11" if sparse else "6", *(["tsv"] if sparse else []),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.environ.get("PATH", os.defpath), "OMP_THREAD_LIMIT": "1"},
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(image), timeout=12 if sparse else 8)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    text = output.decode(errors="replace") if process.returncode == 0 else ""
    return _spatial_lines(text) if sparse else text


def _date_values(value: str, today: date) -> set[tuple[date, int]]:
    if match := _EN_DATE.fullmatch(value):
        day = int(match[1] or match[4])
        month = _EN_MONTHS[(match[2] or match[3]).lower()]
        value = f"{day}.{month}" + (f".{match[5]}" if match[5] else "")
    candidates = [value]
    if "/" in value:
        day, month, *year = value.split("/")
        if 1 <= int(day) <= 12 and 1 <= int(month) <= 31:
            candidates.append("/".join((month, day, *year)))
    return {parsed for candidate in candidates
            if (parsed := parse_date_input(candidate, today)) and parsed[0] >= today}


def _amount_options(lines: list[str], due_rows: set[int]) -> list[dict[str, Any]]:
    options: dict[tuple[int, str], tuple[int, str]] = {}
    for index, line in enumerate(lines):
        matches = list(_AMOUNT.finditer(line))
        if not matches:
            continue
        prev = lines[index - 1] if index else ""
        label_line = line
        if prev and _AMOUNT.fullmatch(line) and not _AMOUNT.search(prev) and not _DATE.search(prev):
            label_line = f"{prev} {line}"
        other = next((label for pattern, label in _OTHER_AMOUNT if pattern.search(label_line)), "")
        primary = bool(_PRIMARY_AMOUNT.search(label_line))
        nearby = any(0 <= due_index - index <= 2 for due_index in due_rows)
        rank = 0 if primary and not other else 1 if nearby and not other else 2 if not other else 3
        role = other or ("списание" if rank == 0 else "")
        for match in matches:
            raw = _THOUSANDS.sub("", match[0])
            raw = re.sub(r"[PР]$", "₽", raw, flags=re.IGNORECASE)
            parsed = parse_amount_and_currency(raw)
            if parsed and parsed[1]:
                key = (parsed[0], parsed[1])
                previous = options.get(key)
                if previous is None or rank < previous[0]:
                    options[key] = (rank, role)
    if not options:
        return []
    best = min(rank for rank, _ in options.values())
    if best == 3:
        return []
    # Exclude clearly different figures when there is a uniquely grounded charge.
    selected = [(key, rank, role) for key, (rank, role) in options.items()
                if rank == best or (best >= 2 and rank == 3)]
    selected.sort(key=lambda item: item[1])
    return [{"amount_minor": amount, "currency": currency, "label": role}
            for (amount, currency), _, role in selected[:4]]


def screenshot_fields(text: str, today: date, caption: str = "") -> dict[str, Any]:
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    if not lines:
        return {}
    history = [
        (parsed[0], line)
        for line in lines
        if (match := _HISTORY_ROW.search(line))
        and (parsed := parse_date_input(match[1], today))
        and parsed[0] >= today
    ]
    fields: dict[str, Any] = {}
    due_rows = set()
    if history:
        latest = max(due for due, _ in history)
        lines_for_fields = [line for due, line in history if due == latest]
        dates = {(latest, latest.day)}
    else:
        lines_for_fields = lines
        dates = set()
        for index, line in enumerate(lines):
            found = list(_DATE.finditer(line))
            if (not found and index and _LABEL_ONLY.fullmatch(lines[index - 1])
                    and (match := _DATE_ONLY.fullmatch(line))):
                found = [match]
            for match in found:
                values = _date_values(match["value"], today)
                if values:
                    due_rows.add(index)
                    dates.update(values)
    if dates:
        choices = [{"next_billing_date": due.isoformat(), "anchor_day": anchor}
                   for due, anchor in sorted(dates)]
        if len(choices) == 1:
            fields.update(choices[0])
        else:
            fields["photo_dates"] = choices[:4]
    amounts = _amount_options(lines_for_fields, due_rows)
    if len(amounts) == 1:
        fields.update({key: value for key, value in amounts[0].items() if key != "label"})
    elif amounts:
        fields["photo_amounts"] = amounts
    periods = {
        period for match in _PERIOD.finditer("\n".join(lines_for_fields))
        if (period := parse_period_input(match[0].strip("()+ ").lower().removeprefix("every ").replace("annually", "yearly")))
    }
    if len(periods) == 1:
        fields["billing_period"] = periods.pop()

    name = " ".join(caption.split())
    if not name and not history and fields:
        first_line = re.split("[©®]", lines[0], maxsplit=1)[0].strip(" ✓✔")
        if (
            not re.search(r"счета|баланс|история|мои подписки|автопродлен|balance|billing history|subscriptions", first_line, re.IGNORECASE)
            and not _AMOUNT.search(first_line)
            and not _DATE.search(first_line)
            and not _LABEL_ONLY.fullmatch(first_line)
            and not _PRIMARY_AMOUNT.search(first_line)
            and re.search(r"[а-яёa-z]", first_line, re.IGNORECASE)
        ):
            name = first_line
    if name and len(name) <= 80:
        fields["name"] = name
    return fields


def merge_screenshot_fields(primary: dict[str, Any], retry: dict[str, Any]) -> dict[str, Any]:
    result = {**retry, **primary}
    for alternatives, keys in (
        ("photo_amounts", ("amount_minor", "currency")),
        ("photo_dates", ("next_billing_date", "anchor_day")),
    ):
        choices: dict[tuple, dict] = {}
        for reading in (primary, retry):
            candidates = reading.get(alternatives, [])
            if keys[0] in reading:
                candidates = [{key: reading[key] for key in keys}]
            for option in candidates:
                choice_key = tuple(option[key] for key in keys)
                if choice_key not in choices or option.get("label"):
                    choices[choice_key] = option
        if len(choices) > 1:
            for key in keys:
                result.pop(key, None)
            result[alternatives] = list(choices.values())[:4]
    if primary.get("billing_period") and retry.get("billing_period") and primary["billing_period"] != retry["billing_period"]:
        result.pop("billing_period", None)
    return result
