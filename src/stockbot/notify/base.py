"""알림 인터페이스.

알림은 매매를 막으면 안 된다: notify() 는 큐에 넣고 바로 돌아오며, 전송 실패는 로그만 남긴다.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

# 명령 처리기: (명령 이름, 인자 문자열) → 답장 (빈 문자열이면 답장 안 함)
CommandHandler = Callable[[str, str], Awaitable[str]]


class Notifier(Protocol):
    handler: CommandHandler | None

    def notify(self, text: str) -> None:
        """메시지를 보내도록 예약한다 (즉시 반환)."""

    def start(self) -> None:
        """백그라운드 전송(·명령 수신)을 시작한다."""

    async def aclose(self) -> None:
        """남은 메시지를 (제한 시간 안에) 보내고 끝낸다."""


class NullNotifier:
    """알림을 쓰지 않을 때."""

    def __init__(self) -> None:
        self.handler: CommandHandler | None = None

    def notify(self, text: str) -> None:
        pass

    def start(self) -> None:
        pass

    async def aclose(self) -> None:
        pass
