"""Conservative extraction of payment drafts from screenshots."""
from __future__ import annotations

import asyncio
import calendar
import csv
import logging
import math
import os
import re
from datetime import date
from io import BytesIO, StringIO
from typing import Any

from PIL import Image, ImageOps

from payping.models import period_spec
from payping.parsing import (
    MONTH_NAMES_RU,
    parse_amount_and_currency,
    parse_date_input,
    parse_period_input,
)

logger = logging.getLogger(__name__)
MAX_PHOTO_BYTES = 4 * 1024 * 1024
MAX_PHOTO_PIXELS = 8_000_000
OCR_PIXEL_BUDGET = 4_000_000


class RecognitionUnavailable(Exception):
    """The OCR engine or language files are missing."""
_CURRENCY = r"₽|€|\$|₸|£|[PР]|[TТ]|тг|тенге|руб(?:\.|лей|ля|ль)?|RUB|USD|EUR|KZT|GBP"
_NUMBER = (
    r"(?:\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?"
    r"|\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?"
    r"|\d+(?:[ \u00a0]\d{3})*(?:[.,]\d{1,2})?)"
)
_THOUSANDS = re.compile(r"(?<=\d)[.,](?=\d{3}(?:[.,]|\D|$))")
_AMOUNT = re.compile(
    rf"(?<![\w.,])(?:(?:US\$|[$€£₽₸]|USD|EUR|RUB|KZT|GBP)\s*{_NUMBER}|{_NUMBER}\s*(?:{_CURRENCY}))(?!\w)",
    re.IGNORECASE,
)
_EN_MONTHS = {label.lower(): month for month in range(1, 13)
              for label in (calendar.month_name[month], calendar.month_abbr[month])}
_EN_MONTH = "|".join(sorted(_EN_MONTHS, key=len, reverse=True))
_RU_MONTH = "|".join(sorted(MONTH_NAMES_RU, key=len, reverse=True))
_EN_DATE = re.compile(
    rf"(?:(\d{{1,2}})\s+({_EN_MONTH})\.?|({_EN_MONTH})\.?\s+(\d{{1,2}}))(?:,?\s+(\d{{4}}))?",
    re.IGNORECASE,
)
_DATE_VALUE = (
    r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?"
    rf"|\d{{1,2}}\s+(?:{_RU_MONTH})\b(?:\.?\s+\d{{4}}\b)?|{_EN_DATE.pattern}"
)
_DUE_LABEL = (
    r"спишется|списание|следующ\w*(?:\s+(?:списани[ея]|плат[её]ж\w*|оплат\w*|продлени[ея]))?"
    r"|(?:подписка\s+)?(?:продлится|продлевается|продлена\s+до|продление)"
    r"|дата\s+(?:следующ\w+\s+)?(?:списания|продления|платежа|оплаты)"
    r"|(?:к\s+оплате|оплачен\w*|действует|активн\w*)\s+до"
    r"|next\s+(?:billing(?:\s+date)?|payment(?:\s+date)?|charge|renewal)"
    r"|(?:auto-?)?renews(?:\s+on)?|renewal\s+date|due(?:\s+(?:date|on))?"
    r"|(?:valid|active)\s+until|expires(?:\s+on)?"
)
_DATE = re.compile(rf"\b(?:{_DUE_LABEL})\s*[:·–-]?\s*(?P<value>{_DATE_VALUE})", re.IGNORECASE)
_DATE_ONLY = re.compile(rf"^(?P<value>{_DATE_VALUE})$", re.IGNORECASE)
_LABEL_ONLY = re.compile(rf"^(?:{_DUE_LABEL})\s*[:·–-]?$", re.IGNORECASE)
_PER = r"(?:\s*в\s*|\s*/\s*|\s+per\s+|\s+a\s+)"
_PRICE_TAIL = rf"(?:{_CURRENCY}|\d){_PER}"
_PRICE_PERIODS = (
    (re.compile(rf"{_PRICE_TAIL}(?:месяц|мес\.?|month|mo)\b", re.IGNORECASE), "monthly"),
    (re.compile(rf"{_PRICE_TAIL}(?:год|year|yr)\b", re.IGNORECASE), "yearly"),
    (re.compile(rf"{_PRICE_TAIL}(?:неделю|нед\.?|week|wk)\b", re.IGNORECASE), "weekly"),
    (re.compile(r"\bгодов\w+\s+(?:подписк|тариф|план)|\bannual(?:ly)?\s+(?:plan|subscription)"
                r"|\byearly\s+plan|\(yearly\)|\(annual\)|\(годовая\)", re.IGNORECASE), "yearly"),
    (re.compile(r"\bмесячн\w+\s+(?:подписк|тариф|план)|\bmonthly\s+plan", re.IGNORECASE), "monthly"),
)
_MONTHLY_FIGURE = re.compile(
    r"(?:\bв\s*|/\s*|\bper\s+|\ba\s+)(?:месяц|мес\.?|month|mo)\b", re.IGNORECASE
)
_EQUIVALENT = re.compile(
    r"(?:^|\s)[≈~=]\s*(?:US)?[$€£₽₸]?\s*\d|около|примерно|в среднем|всего\s+\d"
    r"|monthly average|equivalent",
    re.IGNORECASE,
)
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
    r"\b(?:сумма(?: (?:списания|платежа|продления))?|к оплате|стоимость|цена|абонентская плата"
    r"|renewal price|(?:plan )?price|amount(?: due)?|next payment|you(?:'ll| will) be charged)\b",
    re.IGNORECASE,
)
_OTHER_AMOUNT = (
    (re.compile(r"пополн|top.up|add funds", re.IGNORECASE), "пополнение"),
    (re.compile(r"баланс|balance|доступно|available", re.IGNORECASE), "баланс"),
    (_EQUIVALENT, "в месяц"),
    (re.compile(r"скидк|discount|эконом|save\s", re.IGNORECASE), "скидка"),
)


def _icon_noise_word(text: str, confidence: float) -> bool:
    """Short low-confidence guesses are usually app icons, avatars or status bar glyphs."""
    if re.search(r"[\d$€£₽₸]", text):
        return False
    return len(text) <= 2 and confidence < 60 or re.fullmatch(r"[©®@°|]+", text) is not None


def _spatial_lines(tsv: str) -> str:
    """Reassemble words on the same visual row, including columns in sparse layouts."""
    words = []
    for row in csv.DictReader(StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row.get("level") != "5" or not (row.get("text") or "").strip():
            continue
        try:
            top, left, height = (int(row[key]) for key in ("top", "left", "height"))
            confidence = float(row.get("conf") or 100)
        except (KeyError, TypeError, ValueError):
            continue
        text = row["text"].strip()
        if _icon_noise_word(text, confidence):
            continue
        words.append((top + height / 2, left, height, text))
    lines = []
    for center, left, height, word in sorted(words):
        if not lines or center - lines[-1][0] > max(3, min(height, lines[-1][1]) * 0.4):
            lines.append((center, height, []))
        lines[-1][2].append((left, height, word))
    return "\n".join(_join_row(sorted(row)) for _, _, row in lines)


def _join_row(row: list[tuple[int, int, str]]) -> str:
    """Join a visual row, dropping single glyphs far taller than the text beside them.

    A round logo next to a price is often read as "6" or "@", which would turn "399 ₽" into
    "6 399 ₽".
    """
    if len(row) > 1:
        heights = sorted(height for _, height, _ in row)
        typical = heights[len(heights) // 2 - (len(heights) % 2 == 0)]
        row = [item for item in row if not (len(item[2]) == 1 and item[1] > typical * 1.8)]
    return " ".join(word for _, _, word in row)


def supported_document_image(image: bytes) -> bool:
    try:
        with Image.open(BytesIO(image), formats=["JPEG", "PNG"]) as source:
            return (
                source.format in {"JPEG", "PNG"}
                and source.width * source.height <= MAX_PHOTO_PIXELS
            )
    except (OSError, Image.DecompressionBombError):
        return False


OCR_TARGET_LONGEST = 2560
# The sparse retry reads at another size: Tesseract errors on large glyphs depend on scale.
OCR_RETRY_LONGEST = 2000


def _mostly_dark(gray: Image.Image) -> bool:
    return sum(gray.histogram()[:96]) > gray.width * gray.height / 2


def prepare_image(image: bytes, *, retry: bool) -> bytes:
    """Give Tesseract dark text on a light page at a size it reads well.

    Telegram shrinks photos to 1280 px, which leaves phone UI text around 10-15 px tall;
    Tesseract is most accurate at roughly 25-35 px, so small screenshots are enlarged.
    """
    with Image.open(BytesIO(image), formats=["JPEG", "PNG"]) as source:
        width, height = source.size
        pixels = width * height
        if pixels > MAX_PHOTO_PIXELS:
            raise ValueError("Screenshot is too large")
        source = ImageOps.exif_transpose(source)
        width, height = source.size
        gray = source.convert("L")
    longest = max(width, height)
    target = OCR_RETRY_LONGEST if retry else OCR_TARGET_LONGEST
    scale = min(target / longest, 3.0) if longest < target else 1.0
    if pixels * scale * scale > OCR_PIXEL_BUDGET:
        scale = math.sqrt(OCR_PIXEL_BUDGET / pixels)
    if abs(scale - 1.0) > 0.05:
        gray = gray.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))), Image.Resampling.LANCZOS
        )
    if _mostly_dark(gray):
        gray = ImageOps.invert(gray)
    if retry:
        gray = ImageOps.autocontrast(gray, cutoff=1)
    output = BytesIO()
    gray.save(output, format="PNG")
    return output.getvalue()


async def recognize_photo(image: bytes, *, sparse: bool = False) -> str:
    try:
        image = await asyncio.to_thread(prepare_image, image, retry=sparse)
    except (OSError, ValueError, Image.DecompressionBombError):
        return ""
    mode = "11" if sparse else "6"
    try:
        process = await asyncio.create_subprocess_exec(
            "tesseract", "stdin", "stdout", "-l", "rus+eng", "--psm",
            mode, "tsv",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"PATH": os.environ.get("PATH", os.defpath), "OMP_THREAD_LIMIT": "1"},
        )
    except FileNotFoundError as exc:
        logger.error("Screenshot OCR: Tesseract executable missing")
        raise RecognitionUnavailable from exc
    try:
        output, stderr = await asyncio.wait_for(process.communicate(image), timeout=20 if sparse else 15)
    except TimeoutError:
        logger.warning("Screenshot OCR timed out (PSM %s)", mode)
        raise
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if b"Failed loading language" in stderr or b"Error opening data file" in stderr:
        logger.error("Screenshot OCR: Tesseract language data missing (rus or eng)")
        raise RecognitionUnavailable
    if process.returncode != 0:
        logger.warning("Screenshot OCR exited with status %s (PSM %s)", process.returncode, mode)
        return ""
    text = output.decode(errors="replace")
    return _spatial_lines(text)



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


def _periods(lines: list[str]) -> set[str]:
    found = {
        period for match in _PERIOD.finditer("\n".join(lines))
        if (period := parse_period_input(match[0].strip("()+ ").lower().removeprefix("every ").replace("annually", "yearly")))
    }
    return found | {period for line in lines for pattern, period in _PRICE_PERIODS if pattern.search(line)}


def _longer_than_month(period: str) -> bool:
    spec = period_spec(period)
    if spec is None:
        return False
    count, unit = spec
    return {"days": count / 30, "weeks": count / 4.3, "months": count, "years": count * 12}.get(unit, 0) > 1.5


def _amount_options(lines: list[str], due_rows: set[int], long_plan: bool) -> list[dict[str, Any]]:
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
        if not other and long_plan and _MONTHLY_FIGURE.search(line):
            other = "в месяц"  # the "≈" can be lost by OCR
        primary = bool(_PRIMARY_AMOUNT.search(label_line))
        nearby = any(0 <= due_index - index <= 2 for due_index in due_rows)
        rank = 0 if primary and not other else 1 if nearby and not other else 2 if not other else 3
        role = other or ("списание" if rank == 0 else "")
        for match in matches:
            raw = re.sub(r"^US\$", "$", _THOUSANDS.sub("", match[0]), flags=re.IGNORECASE)
            raw = re.sub(r"[PР]$", "₽", raw, flags=re.IGNORECASE)
            raw = re.sub(r"(?<=[\d\s])[TТ]$", "₸", raw, flags=re.IGNORECASE)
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
    # On a quarterly or annual plan a "per month" figure is only the equivalent,
    # even when OCR lost the "≈".
    base_lines = [line for line in lines_for_fields if not _EQUIVALENT.search(line)]
    long_plan = any(
        _longer_than_month(period)
        for period in _periods([line for line in base_lines if not _MONTHLY_FIGURE.search(line)])
    )
    amounts = _amount_options(lines_for_fields, due_rows, long_plan)
    if len(amounts) == 1:
        fields.update({key: value for key, value in amounts[0].items() if key != "label"})
    elif amounts:
        fields["photo_amounts"] = amounts
    periods = _periods(
        [line for line in base_lines if not (long_plan and _MONTHLY_FIGURE.search(line))]
    )
    if len(periods) == 1:
        fields["billing_period"] = periods.pop()

    name = " ".join(caption.split())
    if not name and not history and fields:
        name = _service_name(lines)
    if name and len(name) <= 80:
        fields["name"] = name
    return fields


_CHROME_LINE = re.compile(
    r"^(?:\d{1,2}:\d{2}\b|[‹<«←]|(?:назад|back|васк|готово|done|отмена|cancel|закрыть|close)\b)",
    re.IGNORECASE,
)
_GENERIC_TITLE = re.compile(
    r"^(?:(?:мои|my|ваши|your)\s+)?(?:подписки|subscriptions?|подписка|subscription"
    r"|управлени\w*\s+подпиской|manage\s+subscriptions?|membership(?:\s*&\s*billing)?|billing"
    r"|(?:мой\s+)?тариф|тарифы|оплата|платежи|payments?|регулярн\w+\s+платеж\w*|автоплат\w*"
    r"|настройки|settings|account|аккаунт|профиль|profile|plan|план|подробнее|details)$"
    r"|^(?:подписка|subscription|plan)?\s*(?:активна|active|оформлена|отключена|cancell?ed)$"
    r"|счета|баланс|история|автопродлен|balance|billing history",
    re.IGNORECASE,
)
_NAME_PREFIX = re.compile(r"^(?:подписка|subscription)\s+(?=\S)", re.IGNORECASE)
_ICON_NOISE = re.compile(r"^(?:[^\w\s]{1,2}|\w[^\w\s]{1,2}|\w)\s+(?=\w{3})")


def _service_name(lines: list[str]) -> str:
    """Pick the first line that reads like a service name, skipping status bar and headers."""
    for line in lines[:6]:
        candidate = _ICON_NOISE.sub("", re.sub(r"^[©®@°•·|]+\s*", "", line))
        candidate = re.split("[©®]", candidate, maxsplit=1)[0].strip(" ✓✔·•|—-")
        if not candidate or _CHROME_LINE.match(candidate) or _GENERIC_TITLE.search(candidate):
            continue
        if (
            _AMOUNT.search(candidate) or _DATE.search(candidate) or _PERIOD.search(candidate)
            or _LABEL_ONLY.fullmatch(candidate) or _PRIMARY_AMOUNT.search(candidate)
            or not re.search(r"[а-яёa-z]{2}", candidate, re.IGNORECASE)
        ):
            # A due date or a price means we are past the header.
            if _AMOUNT.search(candidate) or _DATE.search(candidate):
                break
            continue
        return _NAME_PREFIX.sub("", candidate)
    return ""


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
