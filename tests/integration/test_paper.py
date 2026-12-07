"""stockbot paper — 가짜 토스 REST(respx) + 가짜 웹소켓 + 가짜 시계로 끝까지 돌린다.

핵심 확인: 신호 → 리스크 → DB → 가상 체결 흐름, 재실행 시 계좌 이어짐, **주문 API 호출 없음**.
"""

import asyncio
import json
from datetime import datetime, timedelta
from decimal import Decimal

import httpx

from stockbot.app import run_paper
from stockbot.clock import KST
from stockbot.storage import connect
from stockbot.storage.orders import OrderStore

from tests.conftest import load_fixture

START = datetime(2026, 12, 8, 0, 30, 3, tzinfo=KST)  # 뉴욕 12-07(월) 10:30 → 미국 정규장
CROSS = datetime(2026, 12, 8, 0, 32, tzinfo=KST)  # 이 1분봉부터 가격 상승 → 골든크로스


class Clock:
    def __init__(self) -> None:
        self.t = START

    def __call__(self) -> datetime:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)
        await asyncio.sleep(0)


class FakeConn:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.q: asyncio.Queue = asyncio.Queue()

    async def send(self, m: str) -> None:
        self.sent.append(m)
        if m != "PING":
            decl = json.loads(m)
            subs = [f"{d['type']}:{c}" for d in decl if "type" in d for c in d["codes"]]
            await self.q.put(json.dumps({"type": "subscriptions", "subscribed": subs, "rejected": []}))

    async def recv(self):
        item = await self.q.get()
        if item is None:
            from stockbot.toss.ws import WsClosed

            raise WsClosed("closed")
        return item

    async def close(self) -> None:
        await self.q.put(None)


def candles_route(clock: Clock):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["interval"] == "1m"
        now = clock()
        end = now.replace(second=0, microsecond=0) + timedelta(minutes=1)  # 진행 중인 봉 포함
        out = []
        ts = end
        for _ in range(int(request.url.params["count"])):
            price = "110" if ts >= CROSS else "100"
            out.append({"timestamp": ts.isoformat(), "openPrice": price, "highPrice": price, "lowPrice": price,
                        "closePrice": price, "volume": "10", "currency": "USD"})
            ts -= timedelta(minutes=1)
        return httpx.Response(200, json={"result": {"candles": out, "nextBefore": None}})

    return handler


def strategy_file(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text(
        'name: pt\nstrategy: sma_cross\ntimeframe: 1m\nsymbols: ["AAPL"]\nparams: {fast: 2, slow: 3, weight: 0.1}\n',
        "utf-8",
    )
    return p


async def _run(app_config, secrets, api, tmp_path, clock, **kw):
    api.get("/api/v1/stocks").respond(json=load_fixture("stocks"))
    api.get("/api/v1/stocks/AAPL/warnings").respond(json={"result": []})
    api.get("/api/v1/candles").mock(side_effect=candles_route(clock))
    conns: list[FakeConn] = []

    async def connector(url, headers):
        assert headers["Authorization"].startswith("Bearer ")
        c = FakeConn()
        conns.append(c)
        return c

    lines: list[str] = []
    code = await run_paper(
        app_config, secrets, strategy_file(tmp_path), out=lines.append, ws_connector=connector,
        clock=clock, sleep=clock.sleep, **kw,
    )
    return code, "\n".join(lines), conns


async def test_paper_end_to_end(app_config, secrets, api, tmp_path):
    clock = Clock()
    code, out, conns = await _run(app_config, secrets, api, tmp_path, clock, minutes=4)
    assert code == 0, out
    assert "페이퍼 시작: pt (1m) AAPL" in out and "장 열림: AAPL" in out
    assert "[신호] AAPL 골든크로스 SMA2>3 → BUY 9주 주문 pt-" in out
    assert "[체결]" in out and "BUY AAPL 9주" in out
    assert "페이퍼 종료" in out and "보유 AAPL 9주" in out
    # 웹소켓은 체결 채널만 구독 (주문 채널 없음)
    decl = json.loads(conns[0].sent[0])
    assert decl[1:] == [{"type": "trade:us", "codes": ["AAPL"]}]

    conn = connect(app_config.db_path)
    store = OrderStore(conn)
    [fill] = store.load_fills("paper", "pt")
    assert fill.quantity == 9 and fill.price > Decimal(110)  # 슬리피지
    acc = store.paper_account("pt")
    assert acc.initial_cash == Decimal(10_000) and acc.currency == "USD"
    conn.close()

    # 토스 주문 API 는 한 번도 호출하지 않았다
    for call in api.calls:
        assert call.request.method == "GET" or call.request.url.path == "/oauth2/token", call.request.url
        assert "/orders" not in call.request.url.path


async def test_paper_resumes_and_resets(app_config, secrets, api, tmp_path):
    clock = Clock()
    await _run(app_config, secrets, api, tmp_path, clock, minutes=4)

    clock2 = Clock()
    clock2.t = START + timedelta(minutes=10)
    code, out, _ = await _run(app_config, secrets, api, tmp_path, clock2, minutes=1, cash=Decimal(5))
    assert code == 0, out
    assert "기존 페이퍼 계좌를 이어갑니다" in out
    assert "보유 AAPL 9주" in out  # 이전 실행 체결이 이어진다

    clock3 = Clock()
    code, out, _ = await _run(app_config, secrets, api, tmp_path, clock3, minutes=1, reset=True, cash=Decimal(2000))
    assert "페이퍼 계좌 초기화: pt" in out
    assert "자산 2,000.00 USD" in out


async def test_paper_respects_kill_switch(app_config, secrets, api, tmp_path):
    app_config.data_dir.mkdir(parents=True, exist_ok=True)
    app_config.kill_switch_path.write_text("수동 정지\n", encoding="utf-8")
    code, out, _ = await _run(app_config, secrets, api, tmp_path, Clock(), minutes=4)
    assert code == 0
    assert "킬스위치 작동 중" in out
    assert "주문 안 함: 킬스위치" in out
    assert "[체결]" not in out


async def test_paper_rejects_mixed_markets(app_config, secrets, tmp_path):
    p = tmp_path / "m.yaml"
    p.write_text('name: m\nstrategy: sma_cross\nsymbols: ["AAPL", "005930"]\n', "utf-8")
    lines: list[str] = []
    assert await run_paper(app_config, secrets, p, out=lines.append) == 2
    assert "한 시장" in lines[0]
