"""토스 실시간 웹소켓 클라이언트.

    wss://openapi-ws.tossinvest.com/ws/v1   (Authorization: Bearer {access_token})

- 구독은 선언형 full-replace: JSON 배열 하나가 현재 구독 전체. 바뀔 때마다 통째로 다시 보낸다 (≤ 5회/초).
- 서버는 클라이언트가 180초 동안 아무것도 안 보내면 끊는다 → 60초마다 텍스트 `PING`.
- 끊기면 지수 백오프로 재연결하고 구독을 다시 선언한다.
  `auth-revoked`(토큰 만료·재발급) → 토큰을 새로 받아 재연결. `server-shutdown` → 바로 재연결.
- 거부된 구독(`rejected`)은 같은 이유로 계속 거부되므로 다음 선언부터 뺀다.
- 체결·호가 채널은 유실될 수 있다. 주문 채널은 연결 안에서만 무손실 → 재연결 시 on_connected 훅에서 REST 로 재동기화.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from stockbot.toss.backoff import backoff_delay
from stockbot.toss.errors import IpNotAllowedError

log = logging.getLogger(__name__)

PING_INTERVAL = 60.0
MIN_DECLARE_INTERVAL = 0.25  # 선언 5회/초 한도
MAX_TOPICS = 100


class WsConnection(Protocol):
    async def send(self, message: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    async def close(self) -> None: ...


class WsHandshakeError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"웹소켓 핸드셰이크 실패: HTTP {status}")
        self.status = status


class WsClosed(Exception):
    """연결이 닫힘 (원인 무관)."""


Connector = Callable[[str, dict[str, str]], Awaitable[WsConnection]]


class _WebsocketsConnection:
    """websockets 라이브러리 연결을 WsConnection 으로 감싼다 (닫힘 예외를 WsClosed 로 통일)."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def send(self, message: str) -> None:
        from websockets.exceptions import ConnectionClosed

        try:
            await self._conn.send(message)
        except ConnectionClosed as e:
            raise WsClosed(str(e)) from e

    async def recv(self) -> str | bytes:
        from websockets.exceptions import ConnectionClosed

        try:
            return await self._conn.recv()
        except ConnectionClosed as e:
            raise WsClosed(str(e)) from e

    async def close(self) -> None:
        await self._conn.close()


async def websockets_connector(url: str, headers: dict[str, str]) -> WsConnection:
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus

    try:
        conn = await connect(
            url,
            additional_headers=headers,
            ping_interval=30,  # 표준 ping 으로 죽은 연결 감지 (텍스트 PING 과 별개)
            ping_timeout=30,
            open_timeout=10,
            max_queue=4096,
        )
    except InvalidStatus as e:
        raise WsHandshakeError(e.response.status_code) from e
    return _WebsocketsConnection(conn)


class TokenSource(Protocol):
    async def get_token(self) -> str: ...
    async def refresh(self, stale: str | None = None) -> str: ...


MessageHandler = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class Trade:
    """실시간 체결 (trade:{kr|us}:{symbol})."""

    symbol: str
    price: Decimal
    volume: Decimal
    ts: datetime
    currency: str


def parse_topic(topic: str) -> tuple[str, str]:
    """'trade:us:AAPL' → ('trade:us', 'AAPL'), 'personal:order:1' → ('personal:order', '1')."""
    channel, _, code = topic.rpartition(":")
    if not channel or not code:
        raise ValueError(f"잘못된 topic: {topic!r}")
    return channel, code


def parse_trade(topic: str, data: Mapping[str, Any]) -> Trade:
    _, symbol = parse_topic(topic)
    return Trade(
        symbol=symbol,
        price=Decimal(str(data["price"])),
        volume=Decimal(str(data["volume"])),
        ts=datetime.fromisoformat(str(data["timestamp"])),
        currency=str(data["currency"]),
    )


class WsClient:
    def __init__(
        self,
        url: str,
        tokens: TokenSource,
        *,
        connector: Connector = websockets_connector,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        ping_interval: float = PING_INTERVAL,
        rng: random.Random | None = None,
    ) -> None:
        self._url = url
        self._tokens = tokens
        self._connector = connector
        self._sleep = sleep
        self._clock = clock
        self._ping_interval = ping_interval
        self._rng = rng or random.Random()

        self._wanted: dict[str, set[str]] = {}
        self._rejected: dict[str, str] = {}  # full key → code
        self._subscribed: set[str] = set()
        self._handlers: list[MessageHandler] = []
        self.on_connected: Callable[[bool], Awaitable[None]] | None = None  # 인자: 재연결 여부

        self._conn: WsConnection | None = None
        self._stopping = False
        self._last_declare = -1e9
        self._req = 0
        self._acks = 0
        self._send_lock = asyncio.Lock()
        self.connected = asyncio.Event()
        self.acked = asyncio.Event()
        self.connections = 0  # 성공한 연결 수 (테스트·모니터링용)

    # ── 구독 ──────────────────────────────────────────────
    @property
    def subscribed(self) -> frozenset[str]:
        return frozenset(self._subscribed)

    @property
    def rejected(self) -> dict[str, str]:
        return dict(self._rejected)

    def add_handler(self, handler: MessageHandler) -> None:
        self._handlers.append(handler)

    async def set_subscriptions(self, wanted: Mapping[str, Iterable[str]]) -> None:
        """구독 전체를 교체한다. 연결 중이면 즉시 다시 선언."""
        new = {ch: {str(c) for c in codes} for ch, codes in wanted.items()}
        new = {ch: codes for ch, codes in new.items() if codes}
        total = sum(len(v) for v in new.values())
        if total > MAX_TOPICS:
            raise ValueError(f"연결당 구독은 {MAX_TOPICS}건까지입니다: {total}")
        self._wanted = new
        if self._conn is not None:
            await self._declare()

    def _declaration(self) -> list[dict[str, Any]]:
        self._req += 1
        items: list[dict[str, Any]] = [{"id": f"req-{self._req}"}]
        for ch in sorted(self._wanted):
            codes = sorted(c for c in self._wanted[ch] if f"{ch}:{c}" not in self._rejected)
            if codes:
                items.append({"type": ch, "codes": codes})
        return items

    async def _declare(self) -> None:
        conn = self._conn
        if conn is None:
            return
        async with self._send_lock:
            wait = self._last_declare + MIN_DECLARE_INTERVAL - self._clock()
            if wait > 0:
                await self._sleep(wait)
            self._last_declare = self._clock()
            self.acked.clear()
            await conn.send(json.dumps(self._declaration()))

    # ── 실행 ──────────────────────────────────────────────
    async def stop(self) -> None:
        self._stopping = True
        conn = self._conn
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.close()

    async def run(self) -> None:
        """stop() 할 때까지 연결을 유지한다. 허용 IP 미등록(403)이면 예외로 끝난다."""
        attempt = 0
        while not self._stopping:
            token = await self._tokens.get_token()
            try:
                conn = await self._connector(self._url, {"Authorization": f"Bearer {token}"})
            except WsHandshakeError as e:
                if e.status == 403:
                    raise IpNotAllowedError("웹소켓 접속 IP 가 허용 목록에 없습니다", status=403) from e
                if e.status == 401:
                    log.warning("웹소켓 인증 실패(401) → 토큰 재발급 후 재시도")
                    await self._tokens.refresh(stale=token)
                else:
                    log.warning("웹소켓 연결 실패: %s", e)
                await self._backoff(attempt)
                attempt += 1
                continue
            except (OSError, asyncio.TimeoutError) as e:
                log.warning("웹소켓 연결 실패: %s", e)
                await self._backoff(attempt)
                attempt += 1
                continue

            reconnect = self.connections > 0
            self.connections += 1
            self._conn = conn
            self._subscribed.clear()
            self.connected.set()
            acks_before = self._acks
            pinger = asyncio.create_task(self._pinger(conn))
            reason = "closed"
            try:
                await self._declare()
                if self.on_connected is not None:
                    await self.on_connected(reconnect)
                reason = await self._read(conn)
            except WsClosed as e:
                if not self._stopping:
                    log.warning("웹소켓 연결 끊김: %s", e)
            except OSError as e:
                log.warning("웹소켓 오류: %s", e)
            finally:
                pinger.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pinger
                self._conn = None
                self.connected.clear()
                with contextlib.suppress(Exception):
                    await conn.close()

            if self._stopping:
                break
            if self._acks > acks_before:
                attempt = 0  # 정상 동작하던 연결이 끊긴 것 → 백오프 처음부터
            if reason == "auth-revoked":
                log.warning("웹소켓 토큰 무효(auth-revoked) → 토큰 재발급 후 재연결")
                await self._tokens.refresh(stale=token)
            elif reason == "server-shutdown":
                log.info("서버 재시작 안내(server-shutdown) → 재연결")
                attempt = 0
            await self._backoff(attempt)
            attempt += 1

    async def _backoff(self, attempt: int) -> None:
        if not self._stopping:
            await self._sleep(backoff_delay(attempt, rng=self._rng.random))

    async def _pinger(self, conn: WsConnection) -> None:
        while True:
            await self._sleep(self._ping_interval)
            try:
                async with self._send_lock:
                    await conn.send("PING")
            except (WsClosed, OSError):
                return

    async def _read(self, conn: WsConnection) -> str:
        """연결이 끝날 때까지 프레임을 처리한다. 끝난 이유를 돌려준다."""
        while not self._stopping:
            raw = await conn.recv()
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            try:
                frame = json.loads(text)
            except json.JSONDecodeError:
                log.warning("JSON 이 아닌 프레임 무시: %.80s", text)
                continue
            if not isinstance(frame, dict):
                continue
            kind = frame.get("type")
            if kind == "message":
                await self._dispatch(frame)
            elif kind == "subscriptions":
                self._on_ack(frame)
            elif kind == "error":
                reason = await self._on_error(frame)
                if reason:
                    return reason
            elif kind == "pong":
                pass
            else:
                log.debug("알 수 없는 프레임: %s", kind)
        return "stopped"

    async def _dispatch(self, frame: dict[str, Any]) -> None:
        topic = frame.get("topic")
        data = frame.get("data")
        if not isinstance(topic, str) or not isinstance(data, dict):
            return
        for h in self._handlers:
            try:
                await h(topic, data)
            except Exception:  # 핸들러 버그로 연결이 끊기지 않게
                log.exception("웹소켓 메시지 처리 오류 (%s)", topic)

    def _on_ack(self, frame: dict[str, Any]) -> None:
        self._acks += 1
        self._subscribed = set(frame.get("subscribed") or [])
        rejected = frame.get("rejected") or []
        for r in rejected:
            target, code = r.get("target"), r.get("code")
            if target:
                self._rejected[target] = str(code)
                log.warning("구독 거부: %s (%s) %s", target, code, r.get("message", ""))
        self.acked.set()
        log.info("구독 확정 %d건, 거부 %d건", len(self._subscribed), len(rejected))

    async def _on_error(self, frame: dict[str, Any]) -> str | None:
        err = frame.get("error") or {}
        code = str(err.get("code", ""))
        message = str(err.get("message", ""))
        if code in ("auth-revoked", "server-shutdown"):
            return code
        if code == "rate-limit-exceeded":
            log.warning("구독 선언 한도 초과 → 1초 후 재선언")
            await self._sleep(1.0)
            await self._declare()
            return None
        log.error("웹소켓 오류 프레임: %s %s", code, message)
        self.acked.set()  # 선언 실패도 응답은 받은 것
        return None
