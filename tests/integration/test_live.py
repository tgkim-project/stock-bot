"""stockbot live — 가짜 토스 REST(respx) + 가짜 웹소켓 + 가짜 시계. **실제 주문 없음.**

주문 생성 요청은 가짜 서버가 받아 기록하고, 체결 이벤트(personal:order)를 가짜 웹소켓으로 돌려준다.
"""

import copy
import json
from decimal import Decimal as D

import httpx

from stockbot.live_runner import CONFIRM_FLAG, live_risk_config, run_live
from stockbot.storage import connect
from stockbot.storage.orders import OrderStore

from tests.conftest import load_fixture
from tests.integration.test_paper import Clock, FakeConn, candles_route, strategy_file


def live_config(app_config, **kw):
    live = app_config.live.model_copy(update={
        "enabled": True, "budget": {"USD": D(10_000)}, **kw,
    })
    return app_config.model_copy(update={"live": live})


def holdings(qty):
    h = load_fixture("holdings")
    item = copy.deepcopy(h["result"]["items"][0])
    item.update(symbol="AAPL", name="Apple", marketCountry="US", currency="USD", quantity=str(qty))
    h["result"]["items"] = [item] if qty else []
    return h


class FakeToss:
    """주문을 받으면 110 달러에 전량 체결된 것으로 하고 웹소켓 이벤트를 보낸다."""

    def __init__(self, api, clock, *, outside=0, held=None):
        self.orders: list[dict] = []
        self.conns: list[FakeConn] = []
        self.filled = 0
        self.outside = outside
        self.held = held  # 지정하면 계좌 보유 수량을 이 값으로 고정
        self.snaps: dict[str, dict] = {}
        api.get("/api/v1/stocks").respond(json=load_fixture("stocks"))
        api.get("/api/v1/stocks/AAPL/warnings").respond(json={"result": []})
        api.get("/api/v1/candles").mock(side_effect=candles_route(clock))
        api.get("/api/v1/accounts").respond(json=load_fixture("accounts"))
        api.get("/api/v1/buying-power").respond(json={"result": {"currency": "USD", "cashBuyingPower": "20000"}})
        api.get("/api/v1/holdings").mock(side_effect=lambda req: httpx.Response(200, json=holdings(self.qty)))
        api.post("/api/v1/orders").mock(side_effect=self.on_post)
        api.get(url__regex=r"/api/v1/orders/oid-\d+$").mock(
            side_effect=lambda req: httpx.Response(200, json={"result": self.snaps[req.url.path.rsplit("/", 1)[1]]})
        )

    @property
    def qty(self):
        return self.held if self.held is not None else self.outside + self.filled

    def on_post(self, request):
        body = json.loads(request.content)
        self.orders.append(body)
        qty = int(body["quantity"])
        oid = f"oid-{len(self.orders)}"
        self.filled += qty if body["side"] == "BUY" else -qty
        snap = {
            "orderId": oid, "symbol": body["symbol"], "side": body["side"], "orderType": body["orderType"],
            "timeInForce": "DAY", "status": "FILLED", "price": body.get("price"), "quantity": body["quantity"],
            "currency": "USD", "orderedAt": "2026-12-08T00:32:00+09:00", "canceledAt": None,
            "execution": {"filledQuantity": str(qty), "averageFilledPrice": "110", "filledAmount": str(qty * 110),
                          "commission": "0.99", "tax": "0"},
        }
        self.snaps[oid] = snap
        frame = {"type": "message", "topic": "personal:order:1",
                 "data": {"event": "FILL", "accountSeq": "1", "order": snap}}
        self.conns[-1].q.put_nowait(json.dumps(frame))
        return httpx.Response(200, json={"result": {"orderId": oid, "clientOrderId": body["clientOrderId"]}})

    async def connector(self, url, headers):
        c = FakeConn()
        self.conns.append(c)
        return c


async def _live(cfg, secrets, tmp_path, clock, fake, *, confirmed=True, minutes=4):
    lines: list[str] = []
    code = await run_live(
        cfg, secrets, strategy_file(tmp_path), confirmed=confirmed, minutes=minutes, out=lines.append,
        ws_connector=fake.connector, clock=clock, sleep=clock.sleep,
    )
    return code, "\n".join(lines)


async def test_live_requires_enabled_and_confirmation(app_config, secrets, api, tmp_path):
    clock = Clock()
    lines: list[str] = []
    assert await run_live(app_config, secrets, strategy_file(tmp_path), confirmed=True, out=lines.append) == 2
    assert "live.enabled" in lines[-1]
    cfg = live_config(app_config)
    assert await run_live(cfg, secrets, strategy_file(tmp_path), confirmed=False, out=lines.append, clock=clock) == 2
    assert CONFIRM_FLAG in lines[-1]
    many = tmp_path / "many.yaml"
    many.write_text('name: m\nstrategy: sma_cross\ntimeframe: 1m\nsymbols: ["AAPL", "MSFT", "TSLA"]\n', "utf-8")
    assert await run_live(cfg, secrets, many, confirmed=True, out=lines.append, clock=clock) == 2
    assert "max_symbols" in lines[-1]
    assert not api.calls  # 잠금에 걸리면 토스를 전혀 부르지 않는다


async def test_live_end_to_end_with_fake_toss(app_config, secrets, api, tmp_path):
    clock = Clock()
    fake = FakeToss(api, clock)
    cfg = live_config(app_config)
    code, out = await _live(cfg, secrets, tmp_path, clock, fake)
    assert code == 0, out
    assert "[실거래] 계좌 *******8901" in out and "12345678901" not in out
    assert "봇 예산 10,000.00 USD" in out and "1건 ≤ 10,000.00 USD, 하루 ≤ 10건, 매수 1건 ≤ 예산의 100%" in out
    assert "실거래 시작: pt (1m) AAPL" in out

    # 시장가 신호 → 즉시 체결 지정가 (110 * 1.003 = 110.33)
    [order] = fake.orders
    assert order["clientOrderId"].startswith("pt-")
    assert {k: order[k] for k in ("symbol", "side", "orderType", "timeInForce", "quantity", "price")} == {
        "symbol": "AAPL", "side": "BUY", "orderType": "LIMIT", "timeInForce": "DAY", "quantity": "9", "price": "110.33",
    }
    assert "지정가" in out and "[체결]" in out and "BUY AAPL 9주" in out
    assert "대사 불일치" not in out and "킬스위치 작동" not in out
    assert "실거래 종료" in out and "보유 AAPL 9주" in out

    decl = json.loads(fake.conns[0].sent[0])
    assert {"type": "personal:order", "codes": ["1"]} in decl and {"type": "trade:us", "codes": ["AAPL"]} in decl

    conn = connect(cfg.db_path)
    store = OrderStore(conn)
    [fill] = store.load_fills("toss", "pt")
    assert fill.quantity == 9 and fill.price == 110 and fill.commission == D("0.99")
    assert store.load_fills("paper", "pt") == []
    conn.close()


async def test_live_keeps_outside_holdings_out_of_reconcile(app_config, secrets, api, tmp_path):
    clock = Clock()
    fake = FakeToss(api, clock, outside=5)
    code, out = await _live(live_config(app_config), secrets, tmp_path, clock, fake)
    assert code == 0, out
    assert "봇 밖 보유분은 건드리지 않습니다: AAPL 5주" in out
    assert "대사 불일치" not in out and len(fake.orders) == 1


async def test_live_stops_when_account_has_less_than_ledger(app_config, secrets, api, tmp_path):
    clock = Clock()
    cfg = live_config(app_config)
    fake = FakeToss(api, clock)
    await _live(cfg, secrets, tmp_path, clock, fake)  # 9주 매수
    # 봇 밖에서 팔았다 → 다음 시작 때 계좌 0주 < 장부 9주
    fake.held = 0
    code, out = await _live(cfg, secrets, tmp_path, clock, fake, minutes=2)
    assert "시작 시 계좌 수량이 봇 장부보다 적음" in out and "킬스위치 작동" in out
    assert len(fake.orders) == 1  # 새 주문 없음
    assert cfg.kill_switch_path.exists()


def test_live_risk_config_takes_smaller_limits(app_config):
    cfg = live_risk_config(app_config, "KRW")
    assert cfg.risk.max_order_value["KRW"] == D(1_000_000)  # 1건 한도를 안 적으면 예산과 같다
    assert cfg.risk.max_order_value["USD"] == app_config.risk.max_order_value["USD"]
    assert cfg.risk.max_orders_per_day == 10
    assert cfg.risk.max_order_pct == 1 and cfg.risk.max_position_pct == 1  # 비율 한도는 live 값으로
    assert cfg.risk.max_gross_pct == app_config.risk.max_gross_pct
    assert app_config.risk.max_order_value["KRW"] == D(99_000_000)  # 원본은 그대로
    assert app_config.risk.max_order_pct == D("0.10")
    # 필요해지면 통화별로 따로 정할 수 있다
    live = app_config.live.model_copy(update={"max_order_value": {"KRW": D(100_000)}})
    cfg2 = live_risk_config(app_config.model_copy(update={"live": live}), "KRW")
    assert cfg2.risk.max_order_value["KRW"] == D(100_000)


async def test_live_allows_order_above_paper_ratio_limits(app_config, secrets, api, tmp_path):
    """비율 한도를 live 값(100%)으로 바꿨으므로 예산의 50% 주문도 나간다 (페이퍼 risk 는 10%)."""
    clock = Clock()
    fake = FakeToss(api, clock)
    p = tmp_path / "big.yaml"
    p.write_text(
        'name: pt\nstrategy: sma_cross\ntimeframe: 1m\nsymbols: ["AAPL"]\nparams: {fast: 2, slow: 3, weight: 0.5}\n',
        "utf-8",
    )
    lines: list[str] = []
    code = await run_live(
        live_config(app_config), secrets, p, confirmed=True, minutes=4, out=lines.append,
        ws_connector=fake.connector, clock=clock, sleep=clock.sleep,
    )
    out = "\n".join(lines)
    assert code == 0, out
    [order] = fake.orders
    assert order["quantity"] == "45" and order["price"] == "110.33"  # 45 * 110.33 = 4,964.85 (예산의 약 50%)
    assert "BUY AAPL 45주" in out
