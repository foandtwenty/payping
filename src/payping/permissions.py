from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from payping.models import Space

logger = logging.getLogger(__name__)

_MEMBER_STATUSES = {"creator", "administrator", "member"}
_ADMIN_STATUSES = {"creator", "administrator"}

# What to tell those who may not do what they have asked for.
SETTINGS_REFUSAL = "Настройки группы меняют только администраторы."
MEMBER_REFUSAL = (
    "Не получилось проверить, что ты участник этой группы. "
    "Попробуй ещё раз или сделай меня администратором."
)
BOT_IS_OUT = "Меня больше нет в этой группе. Верни меня и попробуй снова."


async def is_group_member(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in _MEMBER_STATUSES or (member.status == "restricted" and member.is_member)
    except TelegramAPIError as exc:
        logger.warning("get_chat_member failed for chat=%s user=%s: %s", chat_id, user_id, exc)
        return False


async def is_group_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in _ADMIN_STATUSES
    except TelegramAPIError as exc:
        logger.warning("get_chat_member (admin) failed for chat=%s user=%s: %s", chat_id, user_id, exc)
        return False


async def can_edit_space(bot: Bot, space: Space, user_id: int) -> bool:
    if not space.is_group:
        return space.chat_type == "private" and space.chat_id == user_id
    if space.group_edit_policy == "admins":
        return await is_group_admin(bot, space.chat_id, user_id)
    return space.group_edit_policy == "all" and await is_group_member(bot, space.chat_id, user_id)


def edit_refusal(space: Space) -> str:
    """Why ``can_edit_space`` has said no."""
    if space.group_edit_policy == "admins":
        return "Платежи этой группы меняют только администраторы."
    return MEMBER_REFUSAL


async def can_manage_settings(bot: Bot, space: Space, user_id: int) -> bool:
    if space.is_group:
        return await is_group_admin(bot, space.chat_id, user_id)
    return await can_edit_space(bot, space, user_id)
