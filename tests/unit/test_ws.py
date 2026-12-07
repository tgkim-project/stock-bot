"""WsClient — 가짜 웹소켓 연결로 검증 (실제 서버 접속 없음)."""

import asyncio
import json
from decimal import Decimal

import pytest

from stockbot.toss.errors import IpNotAllowedError
from stockbot.toss.ws import WsClient, WsClosed, WsHandshakeError, parse_topic, parse_trade

_CLOSE = object()


class FakeConn:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def send(self, message: str) -> None:
        if self.closed:
            raise WsClosed("closed")
        self.sent.append(message)

    async def recv(self):
        item = await self.incoming.get()
        if item is _CLOSE:
            raise WsClosed("closed")
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.incoming.put_nowait(_CLOSE)

    def push(self, frame) -> None:
        self.incoming.put_nowait(frame if isinstance(frame, str) else json.dumps(frame))

    def declarations(self) -> list[list]:
        return [json.loads(m) for m in self.sent if m != "PING"]


class FakeTokens:
    def __init__(self) -> None:
        self.n = 1
        self.refreshed: list[str | None] = []

    async def get_token(self) -> str:
        return f"tok-{self.n}"

    async def refresh(self, stale=None) -> str:
        self.refreshed.append(stale)
        self.n += 1
        return f"tok-{self.n}"


class Connector:
    def __init__(self, *results) -> None:
        self.results = list(results)
        self.headers: list[dict] = []
        self.conns: list[FakeConn] = []
        self.more = asyncio.Event()

    async def __call__(self, url, headers):
        self.headers.append(headers)
        if not self.results:
            await asyncio.Event().wait()  # 더 이상 연결 안 됨 (테스트 종료 시 취소)
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        self.conns.append(r)
        return r


async def fast_sleep(seconds: float) -> None:
    if seconds >= 60:
        await asyncio.Event().wait()  # PING 주기 같은 긴 대기는 테스트 동안 멈춰 둔다
    await asyncio.sleep(0)


def client(connector, tokens=None, **kw):
    return WsClient("wss://test/ws", tokens or FakeTokens(), connector=connector, sleep=fast_sleep, **kw)


async def until(cond, timeout=2.0):
    async def _wait():
        while not cond():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(_wait(), timeout)


def ack(subscribed, rejected=()):
    return {"type": "subscriptions", "subscribed": list(subscribed), "rejected": list(rejected)}


async def test_declares_and_dispatches_messages():
    conn = FakeConn()
    ws = client(Connector(conn))
    got = []

    async def handler(topic, data):
        got.append((topic, data))

    ws.add_handler(handler)
    await ws.set_subscriptions({"trade:us": ["AAPL", "TSLA"], "trade:kr": ["005930"], "orderbook:kr": []})
    task = asyncio.create_task(ws.run())
    await until(lambda: conn.sent)
    decl = conn.declarations()[0]
    assert decl[0]["id"].startswith("req-")
    assert decl[1:] == [{"type": "trade:kr", "codes": ["005930"]}, {"type": "trade:us", "codes": ["AAPL", "TSLA"]}]

    conn.push(ack(["trade:us:AAPL", "trade:kr:005930"], [{"target": "trade:us:TSLA", "code": "stock-not-found", "message": "x"}]))
    conn.push({"type": "message", "topic": "trade:us:AAPL",
               "data": {"price": "243.26", "volume": "8", "timestamp": "2026-06-18T23:30:00.000+09:00", "currency": "USD"}})
    conn.push("not json")
    conn.push({"type": "pong"})
    await until(lambda: got)
    assert ws.subscribed == {"trade:us:AAPL", "trade:kr:005930"}
    assert ws.rejected == {"trade:us:TSLA": "stock-not-found"}
    t = parse_trade(*got[0])
    assert (t.symbol, t.price, t.volume, t.currency) == ("AAPL", Decimal("243.26"), Decimal(8), "USD")

    # 거부된 항목은 다음 선언에서 빠진다
    await ws.set_subscriptions({"trade:us": ["AAPL", "TSLA", "MSFT"]})
    assert conn.declarations()[-1][1:] == [{"type": "trade:us", "codes": ["AAPL", "MSFT"]}]

    await ws.stop()
    await asyncio.wait_for(task, 1)
    assert conn.closed


async def test_handler_error_does_not_break_connection():
    conn = FakeConn()
    ws = client(Connector(conn))
    seen = []

    async def bad(topic, data):
        raise RuntimeError("bug")

    async def good(topic, data):
        seen.append(topic)

    ws.add_handler(bad)
    ws.add_handler(good)
    task = asyncio.create_task(ws.run())
    await until(lambda: conn.sent)
    conn.push({"type": "message", "topic": "trade:us:A", "data": {}})
    await until(lambda: seen)
    await ws.stop()
    await asyncio.wait_for(task, 1)


async def test_reconnects_and_redeclares_after_drop():
    c1, c2 = FakeConn(), FakeConn()
    ws = client(Connector(c1, c2))
    calls = []

    async def on_connected(reconnect):
        calls.append(reconnect)

    ws.on_connected = on_connected
    await ws.set_subscriptions({"trade:us": ["AAPL"]})
    task = asyncio.create_task(ws.run())
    await until(lambda: c1.sent)
    c1.push(ack(["trade:us:AAPL"]))
    await until(lambda: ws.acked.is_set())
    await c1.close()  # 서버가 끊음
    await until(lambda: c2.sent)
    assert c2.declarations()[0][1:] == [{"type": "trade:us", "codes": ["AAPL"]}]
    assert calls == [False, True]
    assert ws.connections == 2
    await ws.stop()
    await asyncio.wait_for(task, 1)


async def test_auth_revoked_refreshes_token():
    c1, c2 = FakeConn(), FakeConn()
    tokens = FakeTokens()
    conn = Connector(c1, c2)
    ws = client(conn, tokens)
    task = asyncio.create_task(ws.run())
    await until(lambda: c1.sent)
    c1.push({"type": "error", "error": {"code": "auth-revoked", "message": "token is no longer valid"}})
    await until(lambda: c2.sent)
    assert tokens.refreshed == ["tok-1"]
    assert [h["Authorization"] for h in conn.headers] == ["Bearer tok-1", "Bearer tok-2"]
    await ws.stop()
    await asyncio.wait_for(task, 1)


async def test_server_shutdown_reconnects():
    c1, c2 = FakeConn(), FakeConn()
    ws = client(Connector(c1, c2))
    task = asyncio.create_task(ws.run())
    await until(lambda: c1.sent)
    c1.push({"type": "error", "error": {"code": "server-shutdown", "message": "bye"}})
    await until(lambda: c2.sent)
    await ws.stop()
    await asyncio.wait_for(task, 1)


async def test_rate_limited_declaration_is_resent():
    conn = FakeConn()
    ws = client(Connector(conn))
    await ws.set_subscriptions({"trade:us": ["AAPL"]})
    task = asyncio.create_task(ws.run())
    await until(lambda: conn.sent)
    conn.push({"type": "error", "error": {"code": "rate-limit-exceeded", "message": "x"}})
    await until(lambda: len(conn.declarations()) == 2)
    await ws.stop()
    await asyncio.wait_for(task, 1)


async def test_handshake_401_refreshes_and_403_raises():
    good = FakeConn()
    tokens = FakeTokens()
    ws = client(Connector(WsHandshakeError(401), good), tokens)
    task = asyncio.create_task(ws.run())
    await until(lambda: good.sent)
    assert tokens.refreshed == ["tok-1"]
    await ws.stop()
    await asyncio.wait_for(task, 1)

    ws = client(Connector(WsHandshakeError(403)))
    with pytest.raises(IpNotAllowedError):
        await asyncio.wait_for(ws.run(), 1)


async def test_network_error_retries():
    good = FakeConn()
    ws = client(Connector(OSError("refused"), good))
    task = asyncio.create_task(ws.run())
    await until(lambda: good.sent)
    await ws.stop()
    await asyncio.wait_for(task, 1)


async def test_sends_text_ping_periodically():
    conn = FakeConn()
    ws = WsClient("wss://t", FakeTokens(), connector=Connector(conn), sleep=asyncio.sleep, ping_interval=0.01)
    task = asyncio.create_task(ws.run())
    await until(lambda: conn.sent.count("PING") >= 2)
    await ws.stop()
    await asyncio.wait_for(task, 1)


async def test_subscription_limit_and_topic_parsing():
    ws = client(Connector())
    with pytest.raises(ValueError):
        await ws.set_subscriptions({"trade:us": [f"S{i}" for i in range(101)]})
    assert parse_topic("personal:order:3") == ("personal:order", "3")
    with pytest.raises(ValueError):
        parse_topic("nocolon")
