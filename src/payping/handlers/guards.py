"""Checks shared by Telegram handlers at the dispatcher boundary."""

from collections.abc import Awaitable, Callable
from datetime import date
from time import monotonic, time
from typing import Any

from aiogram.types import CallbackQuery, Message

from payping.handlers.helpers import (
    render_panel,
    show_home,
    topic_id,
    try_delete_user_message,
)
from payping.keyboards import way_out_kb
from payping.models import CURRENCIES, TIMEZONE_PRESETS, is_valid_period
from payping.permissions import (
    BOT_IS_OUT,
    SETTINGS_REFUSAL,
    can_edit_space,
    can_manage_settings,
    edit_refusal,
)

STALE = "Эта кнопка устарела. Отправь /start — открою свежий экран."
FORM_CLOSED = "Этот черновик уже закрыт. Открываю главный экран."
Handler = Callable[[Any, dict[str, Any]], Awaitable[Any]]

# A second tap on the same button this many seconds after the first was handled is accidental.
DOUBLE_TAP = 2
_last_taps: dict[int, tuple[float, tuple[int, int, str], int | None]] = {}


def expired(draft: dict[str, Any]) -> bool:
    last_input = draft.get("last_input")
    return last_input is not None and time() - last_input >= 24 * 60 * 60


def _occurrence(value: str) -> bool:
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _method_token(value: str) -> bool:
    return len(value) == 16 and all(char in "0123456789abcdef" for char in value)


def valid_callback(value: str) -> bool:
    if len(value.encode()) > 64 or not value.isascii():
        return False
    parts = value.split(":")
    if parts[0] == "sub":
        if len(parts) < 3 or not parts[2].isdecimal() or not 0 < int(parts[2]) < 2**63:
            return False
        action = parts[1]
        args = parts[3:]
        if action in {"undo", "undo_rem"}:
            return len(args) == 1 and len(args[0]) == 20 and args[0].isdecimal()
        if action in {"paid", "paid_rem"}:
            return len(args) == 1 and _occurrence(args[0])
        if action == "snz":
            return len(args) == 2 and args[0] in {"3h", "1d"} and _occurrence(args[1])
        if action in {"pause", "archive", "manual"}:
            return args in (["0"], ["1"])
        if action == "eper":
            return args == ["custom"] or is_valid_period(":".join(args).removeprefix("repair:"))
        if action == "method":
            return len(args) == 1 and _method_token(args[0])
        if action == "erem":
            return len(args) == 1 and args[0].isdecimal() and int(args[0]) <= 365
        if action == "clear":
            return len(args) == 1 and args[0] in {"method", "note", "promo", "promo_amount"}
        if action == "edit":
            return len(args) == 1 and args[0] in {
                "name",
                "amount",
                "date",
                "period",
                "method",
                "note",
                "remind",
                "promo",
            }
        if action in {"view", "manage", "history"}:
            return not args or (
                len(args) in (1, 2)
                and args[0].isdecimal()
                and (len(args) == 1 or args[1] == "cost")
            )
        return not args and action in {"details", "actions", "del", "del_ok", "eremc"}
    if value.startswith("set:methods:"):
        return (
            len(parts) in (3, 4)
            and parts[2].isdecimal()
            and (len(parts) == 3 or parts[3] == "total")
        )
    if value.startswith(("set:method:", "set:method_remove:", "set:method_rename:")):
        return (
            len(parts) in (3, 4)
            and _method_token(parts[2])
            and (len(parts) == 3 or parts[3] == "total")
        )
    if value.startswith("set:method_del:"):
        return (
            len(parts) in (4, 5)
            and all(_method_token(part) for part in parts[2:4])
            and (len(parts) == 4 or parts[4] == "total")
        )
    if value.startswith("set:cur:total:"):
        return len(parts) == 4 and parts[-1].isdecimal()
    if value.startswith("set:curp:"):
        return (
            len(parts) in (3, 4)
            and parts[2] in CURRENCIES
            and (len(parts) == 3 or parts[3].isdecimal())
        )
    if value.startswith("set:tzp:"):
        return parts[-1] in {zone for _, zone in TIMEZONE_PRESETS} and len(parts) == 3
    if value.startswith("add:save:"):
        return (
            len(parts) == 3
            and len(parts[2]) == 12
            and all(char in "0123456789abcdef" for char in parts[2])
        )
    if value.startswith("add:photo:"):
        return len(parts) == 4 and parts[2] in {"amount", "date"} and parts[3] in {"0", "1", "2", "3"}
    if value.startswith("add:dupe:"):
        return len(parts) == 3 and parts[2].isdecimal() and 0 < int(parts[2]) < 2**63
    if value.startswith("add:method:"):
        return len(parts) == 3 and _method_token(parts[2])
    if value.startswith("add:per:"):
        return is_valid_period(":".join(parts[2:]))
    if value.startswith("set:hour:"):
        return len(parts) == 3 and parts[-1].isdecimal() and int(parts[-1]) < 24
    if value.startswith("add:show:"):
        return len(parts) == 3 and parts[-1] in {
            "review",
            "options",
            "name",
            "amount",
            "date",
            "period",
            "period_custom",
            "method",
            "note",
            "promo",
            "reminders",
            "remind_text",
        }
    if value.startswith("nav:list:"):
        return (
            len(parts) in (3, 4)
            and parts[2].isdecimal()
            and (len(parts) == 3 or parts[3] == "cost")
        )
    if value.startswith(("nav:total:", "nav:archive:")):
        return len(parts) == 3 and parts[-1].isdecimal()
    if value.startswith("add:rem:t:"):
        return len(parts) == 4 and parts[-1].isdecimal() and int(parts[-1]) <= 365
    return value in {
        "noop",
        "nav:home",
        "nav:help",
        "nav:help:settings",
        "nav:settings",
        "nav:total",
        "set:tz",
        "set:tz_custom",
        "set:remind:off",
        "set:time",
        "set:time_custom",
        "set:cur",
        "set:export",
        "set:erase",
        "set:erase:ok",
        "set:export:csv",
        "set:export:ics",
        "set:policy:all",
        "set:policy:admins",
        "set:topic:on",
        "set:topic:off",
        "add:start",
        "add:cancel",
        "add:skip",
        "add:clear",
        "add:date:today",
        "add:date:tomorrow",
        "add:date:d1",
        "add:date:d15",
        "rem:later",
        "rem:3h",
        "rem:1d",
    }


def _is_double_tap(call: CallbackQuery, message: Message, shown: bool) -> bool:
    """Whether the first tap on this button has just been handled and changed the screen."""
    previous = _last_taps.get(call.from_user.id)
    return (
        previous is not None
        and monotonic() - previous[0] < DOUBLE_TAP
        and previous[1] == (message.chat.id, message.message_id, call.data)
        and (not shown or previous[2] == message.edit_date)
    )


async def _remember_tap(handler: Handler, call: CallbackQuery, data: dict[str, Any]) -> Any:
    message = call.message
    assert isinstance(message, Message)
    result = await handler(call, data)
    now = monotonic()
    for user_id, (at, _, _) in list(_last_taps.items()):
        if now - at >= DOUBLE_TAP:
            del _last_taps[user_id]
    tap = (message.chat.id, message.message_id, call.data or "")
    _last_taps[call.from_user.id] = (now, tap, message.edit_date)
    return result


async def _close_form(call: CallbackQuery, data: dict[str, Any], text: str) -> None:
    """The form on the screen is gone: open the main screen instead of leaving dead buttons."""
    await data["state"].clear()
    await call.answer(text, show_alert=True)
    await show_home(data["db"], call, data["settings"].bot_display_name, data["fx_service"])


async def guard_callback(handler: Handler, call: CallbackQuery, data: dict[str, Any]) -> Any:
    message, value = call.message, call.data or ""
    if not isinstance(message, Message):
        await call.answer(STALE, show_alert=True)
        return None
    shown = bool(message.reply_markup) and any(
        button.callback_data == value
        for row in message.reply_markup.inline_keyboard
        for button in row
    )
    if _is_double_tap(call, message, shown):
        await call.answer()
        return None
    if not shown or not valid_callback(value):
        await call.answer(STALE, show_alert=True)
        return None
    state = data["state"]
    if (value.startswith("add:") and value != "add:start") or value.startswith(
        ("sub:method:", "sub:clear:")
    ):
        screen = await data["db"].get_screen(message.chat.id, topic_id(message))
        on_screen = screen is not None and screen.message_id == message.message_id
        if message.chat.type != "private" and (
            not on_screen or screen.owner_id != call.from_user.id
        ):
            someone_else = on_screen and screen.owner_id is not None
            text = "Этот черновик заполняет другой участник." if someone_else else STALE
            await call.answer(text, show_alert=True)
            return None
        draft = await state.get_data()
        in_card = data.get("raw_state") == "AddSubStates:card"
        if (
            draft.get("panel_id") != message.message_id
            or (value.startswith("add:") and not in_card)
            or expired(draft)
        ):
            if on_screen and not (in_card and not expired(draft)):
                await _close_form(call, data, FORM_CLOSED)
            else:
                await call.answer(STALE, show_alert=True)
            return None
        if value.startswith("add:") and value not in draft.get("panel_buttons", ()):
            await call.answer(STALE, show_alert=True)
            return None
        if value.startswith("add:") and value != "add:cancel":
            target = await data["db"].get_space(draft.get("target_chat_id"))
            if not target or not target.is_active:
                await _close_form(call, data, BOT_IS_OUT)
                return None
            if (
                message.chat.type != "private" and target.chat_id != message.chat.id
            ) or not await can_edit_space(data["bot"], target, call.from_user.id):
                await _close_form(call, data, edit_refusal(target))
                return None
            data["add_space"] = target
    elif value.startswith(("rem:", "sub:snz:", "sub:paid_rem:", "sub:undo_rem:")):
        # Actions on a reminder leave the current form in place.
        pass
    elif value.startswith(("nav:", "set:", "sub:", "add:start")):
        data["suggested_name"] = (await state.get_data()).get("suggested_name", "")
        await state.clear()
    return await _remember_tap(handler, call, data)


async def guard_message(handler: Handler, message: Message, data: dict[str, Any]) -> Any:
    state = data.get("state")
    if state is None:
        return await handler(message, data)
    if "command" in data or "typed_words" in data:
        await state.clear()
        result = await handler(message, data)
        await try_delete_user_message(message)
        return result
    raw_state = data.get("raw_state") or ""
    if (
        not raw_state
        or (message.text or "").startswith("/")
        or message.migrate_to_chat_id
        or message.migrate_from_chat_id
    ):
        return await handler(message, data)

    draft = await state.get_data()
    if message.chat.type != "private":
        reply = message.reply_to_message
        screen = await data["db"].get_screen(message.chat.id, topic_id(message))
        if (
            not reply
            or not message.from_user
            or screen is None
            or (screen.message_id, screen.owner_id) != (reply.message_id, message.from_user.id)
        ):
            return None

    async def close(text: str) -> None:
        await state.clear()
        await render_panel(data["db"], message, None, text, reply_markup=way_out_kb())
        await try_delete_user_message(message)

    if expired(draft):
        await close("<b>Прошли сутки без ответа.</b> Начни заново.")
        return None
    in_settings = raw_state.startswith("SettingsStates:")
    check_access = can_manage_settings if in_settings else can_edit_space
    chat_id = draft.get("target_chat_id", message.chat.id)
    space = await data["db"].get_space(chat_id)
    if not space or not space.is_active:
        await close(f"<b>Не получилось сохранить.</b> {BOT_IS_OUT}")
        return None
    if (
        not message.from_user
        or message.sender_chat
        or (message.chat.type != "private" and chat_id != message.chat.id)
        or draft.get("edit_chat_id", message.chat.id) != message.chat.id
        or not await check_access(data["bot"], space, message.from_user.id)
    ):
        refusal = SETTINGS_REFUSAL if in_settings else edit_refusal(space)
        await close(f"<b>Не получилось сохранить.</b> {refusal}")
        return None
    if raw_state == "AddSubStates:card":
        data["add_space"] = space
    if "edit_version" in draft:
        sub = await data["db"].get_subscription(draft["edit_sub_id"])
        if (
            not sub
            or sub.is_archived
            or sub.chat_id != chat_id
            or sub.updated_at != draft["edit_version"]
        ):
            await close("<b>Платёж уже изменился.</b> Открой его заново.")
            return None
        data["edit_sub"] = sub
    return await handler(message, data)
