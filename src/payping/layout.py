"""Keeps the buttons under a message level with the message itself.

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
_NARROW = frozenset(" .,:;!'|()[]·‹›/ijlrtfI")
_WIDE = frozenset("mwMW@%—…●✓жмшщыюфЖМШЩЫЮФ")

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


def level(text: str, keyboard: InlineKeyboardMarkup, *, room: float = _ROOM) -> str:
    """Make an HTML ``text`` at least as wide as the buttons under it."""
    lines = text.split("\n")
    widest, position, quoted = 0.0, 0, False
    inside = False
    for index, line in enumerate(lines):
        inside = inside or "<blockquote" in line
        width = text_width(html.unescape(re.sub(r"<[^>]+>", "", line))) + _QUOTE * inside
        if width > widest:
            widest, position, quoted = width, index, inside
        if "</blockquote>" in line:
            inside = False
    mac_width = widest + (_MAC_QUOTE - _QUOTE) * quoted
    missing = max(buttons_width(keyboard) - widest, _MAC_TEXT - mac_width)
    blanks = min(ceil(missing / BLANK_WIDTH), int((room - widest - _SPACE) / BLANK_WIDTH))
    if blanks <= 0:
        return text
    line = lines[position]
    end = len(line.removesuffix("</blockquote>"))
    lines[position] = f"{line[:end]} {BLANK * blanks}{line[end:]}"
    return "\n".join(lines)


async def level_buttons(
    make_request: NextRequestMiddlewareType, bot: Bot, method: TelegramMethod
) -> object:
    """Every message leaves the bot as wide as its buttons."""
    if (
        isinstance(method, SendMessage | EditMessageText)
        and isinstance(method.reply_markup, InlineKeyboardMarkup)
        and method.reply_markup.inline_keyboard
        and method.text
    ):
        room = _GROUP_ROOM if str(method.chat_id).startswith("-") else _ROOM
        text = level(method.text, method.reply_markup, room=room)
        method = method.model_copy(update={"text": text})
    return await make_request(bot, method)
