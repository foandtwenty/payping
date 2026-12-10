from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    bot_token: str
    bot_display_name: str = "PayPing"
    db_path: Path = Path("data/payping.db")
    scheduler_interval_seconds: int = 30
    log_level: str = "INFO"
    # Telegram user id that receives alerts about crashes and failures. Empty disables them.
    owner_chat_id: int | None = None

    @property
    def state_dir(self) -> Path:
        return self.db_path.parent


def load_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
