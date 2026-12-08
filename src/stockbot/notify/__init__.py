"""알림 (텔레그램)."""

from __future__ import annotations

import httpx

from stockbot.config import NotifyConfig, Secrets
from stockbot.notify.base import CommandHandler, Notifier, NullNotifier
from stockbot.notify.telegram import TelegramApi, TelegramError, TelegramNotifier, parse_command

__all__ = [
    "CommandHandler",
    "Notifier",
    "NullNotifier",
    "TelegramApi",
    "TelegramError",
    "TelegramNotifier",
    "build_notifier",
    "parse_command",
]


def build_notifier(
    cfg: NotifyConfig, secrets: Secrets, *, transport: httpx.AsyncBaseTransport | None = None
) -> tuple[Notifier, str]:
    """설정과 .env 로 알림기를 만든다. (알림기, 사람이 읽을 상태 설명)."""
    if not cfg.telegram:
        return NullNotifier(), "텔레그램 알림 꺼짐 (설정 notify.telegram: false)"
    token = secrets.telegram_bot_token.get_secret_value()
    if not token:
        return NullNotifier(), "텔레그램 알림 없음 (.env 에 TELEGRAM_BOT_TOKEN 없음)"
    if secrets.telegram_chat_id is None:
        return NullNotifier(), "텔레그램 알림 없음 (.env 에 TELEGRAM_CHAT_ID 없음 - `stockbot telegram` 으로 확인)"
    notifier = TelegramNotifier(TelegramApi(token, transport=transport), secrets.telegram_chat_id, commands=cfg.commands)
    return notifier, f"텔레그램 알림 켜짐 (명령 {'받음' if cfg.commands else '안 받음'})"
