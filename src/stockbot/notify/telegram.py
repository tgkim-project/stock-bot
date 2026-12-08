"""텔레그램 Bot API 알림과 명령.

- 알림: sendMessage. 큐에 쌓아 백그라운드에서 1초 간격으로 보낸다 (채팅당 초당 1건 권장).
- 명령: getUpdates 롱폴링. 설정한 chat_id 에서 온 메시지만 처리한다. 5분보다 오래된 명령은 무시한다
  (봇이 꺼져 있던 동안 쌓인 /resume 등이 나중에 실행되지 않게).
- 토큰은 URL 경로에 들어간다. httpx 예외 메시지(URL 포함)를 밖으로 내보내지 않도록 감싸서 다시 던진다.
- 한 봇 토큰으로 getUpdates 를 받는 프로세스는 하나여야 한다 (둘이면 409 Conflict).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import httpx

from stockbot.clock import now_utc
from stockbot.notify.base import CommandHandler

log = logging.getLogger(__name__)

API_URL = "https://api.telegram.org"
MAX_TEXT = 4000  # 텔레그램 한도 4096자
SEND_ATTEMPTS = 3
NO_RETRY_CODES = (400, 401, 403, 404)  # 잘못된 토큰·chat_id, 봇 차단 → 재시도해도 소용없음


class TelegramError(Exception):
    """텔레그램 API 실패. 메시지에 토큰(URL)을 넣지 않는다."""

    def __init__(self, message: str, *, code: int | None = None, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class TelegramApi:
    def __init__(
        self,
        token: str,
        *,
        base_url: str = API_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        if not token:
            raise ValueError("텔레그램 봇 토큰이 비어 있습니다")
        self._client = httpx.AsyncClient(base_url=f"{base_url}/bot{token}", transport=transport, timeout=timeout)

    async def call(self, method: str, payload: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        kwargs: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
        try:
            r = await self._client.post(f"/{method}", json=payload or {}, **kwargs)
        except httpx.HTTPError as e:
            raise TelegramError(f"{method}: 연결 실패 ({type(e).__name__})") from None
        try:
            body = r.json()
        except ValueError:
            raise TelegramError(f"{method}: HTTP {r.status_code}", code=r.status_code) from None
        if not isinstance(body, dict) or not body.get("ok"):
            body = body if isinstance(body, dict) else {}
            params = body.get("parameters") or {}
            code = body.get("error_code", r.status_code)
            desc = body.get("description", "")
            raise TelegramError(f"{method}: {code} {desc}".strip(), code=code, retry_after=params.get("retry_after"))
        return body.get("result")

    async def send_message(self, chat_id: int, text: str) -> None:
        if len(text) > MAX_TEXT:
            text = text[: MAX_TEXT - 10] + "\n…(생략)"
        await self.call("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True})

    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        res = await self.call("getUpdates", payload, timeout=timeout + 10)
        return res if isinstance(res, list) else []

    async def aclose(self) -> None:
        await self._client.aclose()


def parse_command(text: str) -> tuple[str, str] | None:
    """'/stop 점검 중' → ('stop', '점검 중'). '/status@MyBot' 의 봇 이름은 뗀다. 명령이 아니면 None."""
    text = text.strip()
    if not text.startswith("/") or len(text) < 2:
        return None
    head, _, rest = text.partition(" ")
    name = head[1:].split("@", 1)[0].lower()
    return (name, rest.strip()) if name else None


class TelegramNotifier:
    def __init__(
        self,
        api: TelegramApi,
        chat_id: int,
        *,
        handler: CommandHandler | None = None,
        commands: bool = True,
        clock: Callable[[], datetime] = now_utc,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        poll_timeout: int = 30,
        send_interval: float = 1.0,
        max_queue: int = 200,
        max_command_age: timedelta = timedelta(minutes=5),
    ) -> None:
        self.api = api
        self.chat_id = chat_id
        self.handler = handler
        self.commands = commands
        self._clock = clock
        self._sleep = sleep
        self._poll_timeout = poll_timeout
        self._send_interval = send_interval
        self._max_queue = max_queue
        self._max_age = max_command_age
        self._q: asyncio.Queue[str] = asyncio.Queue()
        self._tasks: list[asyncio.Task[None]] = []
        self.sent = 0
        self.failed = 0
        self.dropped = 0

    # ── 전송 ──────────────────────────────────────────────
    def notify(self, text: str) -> None:
        if not text:
            return
        if self._q.qsize() >= self._max_queue:  # 오래된 것부터 버린다
            with contextlib.suppress(asyncio.QueueEmpty):
                self._q.get_nowait()
                self._q.task_done()
                self.dropped += 1
                log.warning("텔레그램 알림 큐가 가득 차 오래된 메시지를 버렸습니다")
        self._q.put_nowait(text)

    def start(self) -> None:
        if self._tasks:
            return
        self._tasks.append(asyncio.create_task(self._sender(), name="telegram-send"))
        if self.commands:
            self._tasks.append(asyncio.create_task(self._receiver(), name="telegram-commands"))

    async def _send(self, text: str) -> bool:
        for attempt in range(SEND_ATTEMPTS):
            try:
                await self.api.send_message(self.chat_id, text)
                self.sent += 1
                return True
            except TelegramError as e:
                if e.code in NO_RETRY_CODES:
                    log.error("텔레그램 전송 실패 (토큰·chat_id 확인): %s", e)
                    break
                log.warning("텔레그램 전송 실패 (%d/%d): %s", attempt + 1, SEND_ATTEMPTS, e)
                if attempt + 1 < SEND_ATTEMPTS:
                    await self._sleep(float(e.retry_after or 2**attempt))
        self.failed += 1
        return False

    async def _sender(self) -> None:
        while True:
            text = await self._q.get()
            try:
                await self._send(text)
            except Exception:  # 알림 때문에 봇이 죽으면 안 된다
                log.exception("텔레그램 전송 중 예외")
            finally:
                self._q.task_done()
            await self._sleep(self._send_interval)

    # ── 명령 ──────────────────────────────────────────────
    async def _receiver(self) -> None:
        offset: int | None = None
        failures = 0
        while True:
            try:
                updates = await self.api.get_updates(offset, self._poll_timeout)
                failures = 0
            except TelegramError as e:
                failures += 1
                if e.code == 409:
                    log.warning("같은 봇 토큰으로 다른 곳에서 명령을 받고 있습니다 (getUpdates 충돌)")
                else:
                    log.warning("텔레그램 명령 수신 실패: %s", e)
                await self._sleep(float(e.retry_after or min(60, 2 ** min(failures, 6))))
                continue
            for u in updates:
                uid = u.get("update_id")
                if isinstance(uid, int):
                    offset = uid + 1
                try:
                    await self.handle_update(u)
                except Exception:
                    log.exception("텔레그램 명령 처리 중 예외")

    async def handle_update(self, update: dict[str, Any]) -> None:
        msg = update.get("message") or {}
        text = msg.get("text")
        chat = (msg.get("chat") or {}).get("id")
        if not isinstance(text, str):
            return
        if chat != self.chat_id:
            log.warning("허용되지 않은 채팅(%s)의 메시지를 무시했습니다", chat)
            return
        parsed = parse_command(text)
        if parsed is None:
            self.notify("명령 목록은 /help")
            return
        name, args = parsed
        sent_at = msg.get("date")
        if isinstance(sent_at, int | float):
            age = self._clock().timestamp() - sent_at
            if age > self._max_age.total_seconds():
                log.warning("오래된 명령 무시: /%s (%.0f초 전)", name, age)
                self.notify(f"{int(age // 60)}분 전에 보낸 /{name} 은 실행하지 않았습니다. 필요하면 다시 보내 주세요.")
                return
        if self.handler is None:
            return
        log.info("텔레그램 명령: /%s %s", name, args)
        try:
            reply = await self.handler(name, args)
        except Exception as e:
            log.exception("명령 처리 오류: /%s", name)
            reply = f"/{name} 처리 오류: {type(e).__name__}: {e}"
        if reply:
            self.notify(reply)

    # ── 종료 ──────────────────────────────────────────────
    async def aclose(self, timeout: float = 10.0) -> None:
        """명령 수신을 멈추고, 남은 알림을 timeout 초 안에 보낸 뒤 닫는다."""
        for t in self._tasks[1:]:
            t.cancel()
        if self._tasks and not self._tasks[0].done():
            try:
                await asyncio.wait_for(self._q.join(), timeout)
            except TimeoutError:
                log.warning("보내지 못한 텔레그램 알림 %d건", self._q.qsize())
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self.api.aclose()
