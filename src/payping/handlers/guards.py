"""Checks shared by Telegram handlers at the dispatcher boundary."""

from collections.abc import Awaitable, Callable
from datetime import date
from time import time
from typing import Any

from aiogram.types import CallbackQuery, Message

from payping.handlers.helpers import render_panel, topic_id, try_delete_user_message
from payping.models import CURRENCIES, TIMEZONE_PRESETS, is_valid_period
from payping.permissions import can_edit_space, can_manage_settings

STALE = "Эта кнопка устарела. Открой /list, /settings или начни добавление через /add."
Handler = Callable[[Any, dict[str, Any]], Awaitable[Any]]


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
        if action == "ecur":
            return (
                len(args) == 2
                and args[0].isdecimal()
                and 0 < int(args[0]) <= 10_000_000_000
                and args[1] in CURRENCIES
            )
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
        "add:date:today",
        "add:date:tomorrow",
        "add:date:d1",
        "add:date:d15",
    }


async def guard_callback(handler: Handler, call: CallbackQuery, data: dict[str, Any]) -> Any:
    message, value = call.message, call.data or ""
    if (
        not isinstance(message, Message)
        or not valid_callback(value)
        or not message.reply_markup
        or not any(
            button.callback_data == value
            for row in message.reply_markup.inline_keyboard
            for button in row
        )
    ):
        await call.answer(STALE, show_alert=True)
        return
    state = data["state"]
    if (value.startswith("add:") and value != "add:start") or value.startswith(("sub:ecur:", "sub:method:")):
        if message.chat.type != "private":
            screen = await data["db"].get_screen(message.chat.id, topic_id(message))
            if screen != (message.message_id, call.from_user.id):
                await call.answer(STALE, show_alert=True)
                return
        draft = await state.get_data()
        if draft.get("panel_id") != message.message_id or (
            value.startswith("add:")
            and (
                data.get("raw_state") != "AddSubStates:card"
                or value not in draft.get("panel_buttons", ())
            )
        ):
            await call.answer(STALE, show_alert=True)
            return
        if expired(draft):
            await state.clear()
            await call.answer(STALE, show_alert=True)
            return
        if value.startswith("add:") and value != "add:cancel":
            target = await data["db"].get_space(draft.get("target_chat_id"))
            if (
                not target
                or not target.is_active
                or (message.chat.type != "private" and target.chat_id != message.chat.id)
                or not await can_edit_space(data["bot"], target, call.from_user.id)
            ):
                await state.clear()
                await call.answer("Нет доступа к этому чату.", show_alert=True)
                return
            data["add_space"] = target
    elif value.startswith(("sub:snz:", "sub:paid_rem:", "sub:undo_rem:")):
        # Actions on a separate reminder leave the current form in place.
        return await handler(call, data)
    elif value.startswith(("nav:", "set:", "sub:", "add:start")):
        await state.clear()
    return await handler(call, data)


async def guard_message(handler: Handler, message: Message, data: dict[str, Any]) -> Any:
    state = data.get("state")
    if state is None:
        return await handler(message, data)
    if "command" in data:
        if data["command"].command != "cancel":
            await state.clear()
        result = await handler(message, data)
        await try_delete_user_message(message)
        return result
    if (
        data.get("raw_state")
        and not (message.text or "").startswith("/")
        and not (message.migrate_to_chat_id or message.migrate_from_chat_id)
    ):
        draft = await state.get_data()
        reply = message.reply_to_message
        if reply and reply.message_id not in {draft.get("reply_id"), draft.get("panel_id")}:
            return
        if message.chat.type != "private":
            screen = await data["db"].get_screen(message.chat.id, topic_id(message))
            if (
                not reply
                or not message.from_user
                or screen != (reply.message_id, message.from_user.id)
            ):
                return
        if expired(draft):
            await state.clear()
            await render_panel(
                data["db"],
                message,
                None,
                "Прошли сутки без ответа. Начни заново через /add, /list или /settings.",
            )
            return
        raw_state = data.get("raw_state") or ""
        check_access = (
            can_manage_settings if raw_state.startswith("SettingsStates:") else can_edit_space
        )
        chat_id = draft.get("target_chat_id", message.chat.id)
        space = await data["db"].get_space(chat_id)
        if (
            not space
            or not space.is_active
            or not message.from_user
            or message.sender_chat
            or (message.chat.type != "private" and chat_id != message.chat.id)
            or draft.get("edit_chat_id", message.chat.id) != message.chat.id
            or not await check_access(data["bot"], space, message.from_user.id)
        ):
            await state.clear()
            await render_panel(
                data["db"], message, None, "Доступ к платежу изменился. Открой список через /list."
            )
            return
        if data.get("raw_state") == "AddSubStates:card":
            data["add_space"] = space
        if "edit_version" in draft:
            sub = await data["db"].get_subscription(draft["edit_sub_id"])
            if (
                not sub
                or sub.is_archived
                or sub.chat_id != chat_id
                or sub.updated_at != draft["edit_version"]
            ):
                await state.clear()
                await render_panel(
                    data["db"], message, None, "Платёж уже изменился. Открой его через /list."
                )
                return
            data["edit_sub"] = sub
    return await handler(message, data)
