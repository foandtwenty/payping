"""Keeps lines unbroken where they should be, and buttons level with the message above them.

A narrow phone breaks a long line anywhere, for example between «16» and «декабря». Spaces that
do not break keep such words together.

Buttons are never narrower than their labels need. Under a shorter text they stick out of the
bubble on Android, and the macOS app stretches them to 320 points when the text is under 200.
Invisible characters after the longest line make such a text as wide as its buttons.
"""

from __future__ import annotations

import html
import re
from math import ceil

from aiogram import Bot
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.methods import EditMessageText, SendMessage, TelegramMethod
from aiogram.types import InlineKeyboardMarkup

# Looks like a space, but Telegram does not trim it at the end of a line.
BLANK = "\u2800"
BLANK_WIDTH = 0.65

# All widths are in parts of the font size, a little over the real ones.
_NARROW = frozenset(" \u00a0.,:;!'|()[]·‹›/ijlrtfI")
_WIDE = frozenset("mwMW@%—…●✓жмшщыюфЖМШЩЫЮФ")
_BOLD_EXTRA = 0.05

# The width of a text under which the macOS app stretches the buttons.
_MAC_TEXT = 16.3
# What the paddings of a quote add to its lines, and the paddings of a bubble to the whole text.
_QUOTE = 2
_MAC_QUOTE = 3
_BUBBLE = 1

# The longest line of a phone 360 points wide, and in a group, where avatars take some of the
# place, of one 384 points wide. The blanks follow a space: where they do not fit after all,
# they wrap alone and do not carry the last word along.
_ROOM = 17.5
_GROUP_ROOM = 15.75
_SPACE = 0.3

# A number stays with its word, a line never begins with «·» or «—» and never ends with a word
# as short as «в» or «за».
_LOOSE_SPACE = re.compile(
    r"(?<=\d) (?=[а-яё])|(?<=\d-го) | (?=[·—] )|(?<=≈) "
    r"|(?<=\b(?i:[авикосу])) |(?<=\b(?i:во|до|за|из|на|не|об|от|по|со)) "
)
# An example short enough to fit on one row. The space after a command is left alone.
_EXAMPLE = re.compile(r"(<code>(?:/\w+ )?)([^<]{1,16}</code>)")


def keep_together(text: str) -> str:
    """Do not break a line at these spaces. A copied example with them is still understood."""
    text = _EXAMPLE.sub(lambda match: match[1] + match[2].replace(" ", "\u00a0"), text)
    return _LOOSE_SPACE.sub("\u00a0", text)


def _char_width(char: str) -> float:
    if char == BLANK:
        return BLANK_WIDTH
    if char in _NARROW:
        return 0.3
    if char in _WIDE:
        return 0.82
    return 0.7 if char.isupper() else 0.55


def text_width(text: str) -> float:
    return sum(map(_char_width, text))


def buttons_width(keyboard: InlineKeyboardMarkup) -> float:
    """The text width these buttons need on Android, where the columns of a row are equal."""
    rows = (
        (max(text_width(button.text) for button in row) + 1) * len(row) + 0.3 * (len(row) - 1)
        for row in keyboard.inline_keyboard
    )
    return max(rows) - _BUBBLE


def _plain(line: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", line))


def _line_width(line: str) -> float:
    bold = "".join(re.findall(r"<b>(.*?)</b>", line))
    return text_width(_plain(line)) + _BOLD_EXTRA * text_width(_plain(bold))


def _wrapped_width(text: str, room: float) -> float:
    """How wide a line is on the phone: one that does not fit continues on the next row."""
    widest = row = 0.0
    for word in text.split(" "):
        width = text_width(word)
        if row and row + _SPACE + width > room:
            widest, row = max(widest, row), width
        else:
            row += width + (_SPACE if row else 0)
    return min(max(widest, row), room)


def level(text: str, keyboard: InlineKeyboardMarkup, *, room: float = _ROOM) -> str:
    """Make an HTML ``text`` at least as wide as the buttons under it."""
    lines = text.split("\n")
    shown = full = 0.0  # The width of the text on a phone and on a computer.
    longest, position, quoted = 0.0, 0, False  # The longest line that fits on one row.
    inside = False
    for index, line in enumerate(lines):
        inside = inside or "<blockquote" in line
        width, frame = _line_width(line), _QUOTE * inside
        full = max(full, width + _MAC_QUOTE * inside)
        shown = max(shown, _wrapped_width(_plain(line), room - frame) + frame)
        if longest < width + frame <= room:
            longest, position, quoted = width + frame, index, inside
        if "</blockquote>" in line:
            inside = False
    if not longest:  # Every line takes several rows, so blanks would only add an empty one.
        return text
    missing = 0.0
    if shown < buttons_width(keyboard):
        missing = buttons_width(keyboard) - longest
    if full < _MAC_TEXT:
        missing = max(missing, _MAC_TEXT - longest - (_MAC_QUOTE - _QUOTE) * quoted)
    needed, spare = missing - _SPACE, room - longest - _SPACE
    blanks = min(ceil(needed / BLANK_WIDTH), int(spare / BLANK_WIDTH))
    if blanks <= 0:
        return text
    line = lines[position]
    end = len(line.removesuffix("</blockquote>"))
    lines[position] = f"{line[:end]} {BLANK * blanks}{line[end:]}"
    return "\n".join(lines)


async def level_buttons(
    make_request: NextRequestMiddlewareType, bot: Bot, method: TelegramMethod
) -> object:
    """Every message leaves the bot with tidy lines and as wide as its buttons."""
    if isinstance(method, SendMessage | EditMessageText) and method.text:
        text = keep_together(method.text)
        keyboard = method.reply_markup
        if isinstance(keyboard, InlineKeyboardMarkup) and keyboard.inline_keyboard:
            room = _GROUP_ROOM if str(method.chat_id).startswith("-") else _ROOM
            text = level(text, keyboard, room=room)
        method = method.model_copy(update={"text": text})
    return await make_request(bot, method)
