"""Tell the bot's owner in Telegram when something breaks.

The bot itself reports errors it can see: a crash on the previous run, scheduler failures and
errors while handling updates. ``deploy/payping-watchdog.py`` covers what the bot cannot report
about itself: the service being down, a silent scheduler and missing backups.
"""

from __future__ import annotations

import logging
from html import escape
from pathlib import Path
from time import monotonic, time

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN = 60 * 60
SEE_LOG = "Подробности в журнале payping.service."


class OwnerAlerts:
    def __init__(self, bot: Bot, owner_chat_id: int | None) -> None:
        self._bot = bot
        self._chat_id = owner_chat_id
        self._last_sent: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return self._chat_id is not None

    async def send(self, key: str, title: str, details: str = "", *, cooldown: float = DEFAULT_COOLDOWN) -> bool:
        """Send at most one alert per ``key`` per ``cooldown`` seconds. Never raises."""
        if self._chat_id is None:
            return False
        now = monotonic()
        last = self._last_sent.get(key)
        if last is not None and now - last < cooldown:
            return False
        self._last_sent[key] = now
        text = f"<b>PayPing · {escape(title)}</b>"
        if details:
            text += f"\n<blockquote>{escape(details[:3000])}</blockquote>"
        try:
            await self._bot.send_message(chat_id=self._chat_id, text=text, parse_mode="HTML")
            return True
        except TelegramAPIError as exc:
            logger.warning("Could not alert the owner (%s)", type(exc).__name__)
        except Exception:
            logger.exception("Could not alert the owner")
        return False

    async def error(self, where: str, exc: BaseException) -> bool:
        """``where`` continues the word «Ошибка»: «в напоминаниях»."""
        kind = type(exc).__name__
        return await self.send(f"error:{where}:{kind}", f"Ошибка {where}", f"{kind}. {SEE_LOG}")


class RunMarker:
    """A file that exists while the bot runs and is removed on a clean stop.

    If it is still there at startup, the previous process crashed or was killed.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def start(self) -> float | None:
        """Create the marker; return the previous unclean start time, if any."""
        previous: float | None = None
        try:
            previous = float(self.path.read_text().strip() or 0)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            previous = 0.0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(f"{time():.0f}\n")
        except OSError as exc:
            logger.warning("Cannot write run marker %s: %s", self.path, exc)
        return previous

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


def touch_heartbeat(path: Path) -> None:
    """Record that the scheduler finished a tick; the watchdog checks the file's age."""
    try:
        path.touch()
    except FileNotFoundError:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        except OSError as exc:
            logger.warning("Cannot write heartbeat %s: %s", path, exc)
    except OSError as exc:
        logger.warning("Cannot write heartbeat %s: %s", path, exc)
