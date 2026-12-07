"""OMS + PaperBroker + OrderStore + Reconciler (메모리 DB)."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from stockbot.broker import BrokerRejected, OrderUpdate, PaperBroker
from stockbot.clock import KST
from stockbot.config import RiskConfig
from stockbot.domain import OrderRequest
from stockbot.execution import CostModel
from stockbot.oms.order_manager import OrderManager
from stockbot.oms.reconciler import Reconciler
from stockbot.portfolio import Portfolio
from stockbot.risk import AccountSnapshot, KillSwitch, RiskManager
from stockbot.storage import connect
from stockbot.storage.orders import OrderStore

D = Decimal
T0 = datetime(2026, 12, 8, 0, 30, tzinfo=KST)


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> datetime:
        return self.t


class Session:
    def __init__(self, open_: bool = True) -> None:
        self.open = open_

    async def is_open(self, symbol, now) -> bool:
        return self.open


class Guard:
    def blocked_reason(self, symbol):
        return None


class Env:
    def __init__(self, tmp_path, cash=D(10_000), session_open=True, broker=None):
        self.clock = Clock()
        self.session = Session(session_open)
        self.conn = connect(":memory:")
        self.store = OrderStore(self.conn)
        self.kill = KillSwitch(tmp_path / "KILL", clock=self.clock)
        self.pf = Portfolio(cash, "USD")
        self.ledger = Portfolio(cash, "USD")
        self.broker = broker or PaperBroker(self.pf, CostModel(D("0.001"), D(0), D(0)), session=self.session, clock=self.clock)
        self.risk = RiskManager(RiskConfig(), self.kill, Guard(), self.session, ["AAPL", "MSFT"], "USD")
        self.fills = []
        self.oms = OrderManager(
            "sma", self.broker, self.store, self.risk, self.kill, self.ledger, clock=self.clock,
            on_fill=self.fills.append, cancel_timeout=0.1,
        )

    def acct(self, prices=None):
        prices = prices or {"AAPL": D(100), "MSFT": D(100)}
        return AccountSnapshot(
            now=self.clock(), equity=self.pf.equity(prices), cash=self.pf.cash,
            positions={s: p.quantity for s, p in self.pf.positions.items()}, prices=prices,
        )


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.conn.close()


def buy(qty=5, symbol="AAPL"):
    return OrderRequest(symbol, "BUY", D(qty), reason="test")


async def test_market_buy_fills_on_tick_and_is_recorded(env):
    o = await env.oms.submit(buy(), env.acct())
    assert o.status == "PENDING" and o.broker_order_id == "paper-1"
    assert env.store.get(o.client_order_id).status == "PENDING"  # write-ahead 후 전송

    await env.broker.on_price("AAPL", D(100), T0)
    assert o.status == "FILLED" and not env.oms.open
    stored = env.store.get(o.client_order_id)
    assert (stored.status, stored.filled_qty, stored.avg_fill_price) == ("FILLED", D(5), D(100))
    [fill] = env.store.load_fills("paper", "sma")
    assert fill.commission == D("0.5") and fill.order_id == o.client_order_id
    assert env.fills == [fill]
    assert env.ledger.position_qty("AAPL") == env.pf.position_qty("AAPL") == 5
    assert (await Reconciler(env.broker, env.ledger, env.kill, ["AAPL"]).run()).ok


async def test_immediate_fill_when_price_known(env):
    await env.broker.on_price("AAPL", D(100), T0)
    o = await env.oms.submit(buy(), env.acct())
    assert o.status == "FILLED"


async def test_stale_price_or_closed_session_waits(env):
    await env.broker.on_price("AAPL", D(100), T0 - timedelta(minutes=10))
    o = await env.oms.submit(buy(), env.acct())
    assert o.status == "PENDING"  # 10분 전 가격으로는 체결 안 함
    env.session.open = False
    await env.broker.on_price("AAPL", D(101), T0)
    assert o.status == "PENDING"


async def test_paper_limit_order(env):
    o = await env.oms.submit(OrderRequest("AAPL", "BUY", D(1), "LIMIT", D(99)), env.acct())
    await env.broker.on_price("AAPL", D(100), T0)
    assert o.status == "PENDING"
    await env.broker.on_price("AAPL", D("98.5"), T0)
    assert o.status == "FILLED" and o.avg_fill_price == D("98.5")


async def test_risk_rejection_is_not_sent(env):
    o = await env.oms.submit(buy(qty=20), env.acct())  # 2,000 = 20% > 매수 1건 10%
    assert o is None
    assert "매수 1건" in env.oms.last_rejection
    assert env.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


async def test_kill_switch_blocks_new_orders(env):
    env.kill.trip("테스트")
    assert await env.oms.submit(buy(), env.acct()) is None
    assert "킬스위치" in env.oms.last_rejection and "테스트" in env.oms.last_rejection


async def test_new_order_cancels_existing_order_first(env):
    first = await env.oms.submit(buy(), env.acct())  # 브로커가 아직 가격을 몰라 대기
    assert first.status == "PENDING"
    second = await env.oms.submit(OrderRequest("AAPL", "SELL", D(1)), env.acct())
    assert env.store.get(first.client_order_id).status == "CANCELED"
    # 보유가 없어 페이퍼 브로커가 매도를 거부
    assert second.status == "REJECTED" and "매도 가능 수량" in second.error
    assert not env.oms.open


async def test_broker_checks_buying_power(env):
    await env.broker.on_price("AAPL", D(100), T0 - timedelta(minutes=10))  # 오래된 가격 → 체결은 안 되고 금액 계산만
    first = await env.oms.submit(buy(qty=9), env.acct())  # 대기 중인 매수가 현금을 잡아 둔다
    assert first.status == "PENDING"
    env.pf.cash = D(1000)
    await env.broker.on_price("MSFT", D(100), T0 - timedelta(minutes=10))
    rich = AccountSnapshot(now=T0, equity=D(100_000), cash=D(100_000), positions={}, prices={"MSFT": D(100)})
    o = await env.oms.submit(buy(qty=5, symbol="MSFT"), rich)  # 리스크는 통과, 브로커가 거부
    assert o.status == "REJECTED" and "매수 가능 금액" in o.error


async def test_unknown_send_result_trips_kill_switch(tmp_path):
    class Broken:
        name = "paper"

        def set_listener(self, listener):
            pass

        async def submit(self, order):
            raise ConnectionError("timeout")

    e = Env(tmp_path, broker=Broken())
    o = await e.oms.submit(buy(), e.acct())
    assert o.status == "UNKNOWN"
    assert e.kill.active and "결과 불명" in e.kill.reason()
    assert e.store.load_open("paper", "sma")[0].status == "UNKNOWN"
    e.conn.close()


async def test_restore_closes_orders_unknown_to_broker(env):
    o = await env.oms.submit(buy(), env.acct())
    assert o.status == "PENDING"
    # 재시작: 새 브로커(페이퍼 미체결은 사라짐) + 새 OMS
    fresh = PaperBroker(Portfolio(D(10_000), "USD"), CostModel(), session=env.session, clock=env.clock)
    oms2 = OrderManager("sma", fresh, env.store, env.risk, env.kill, Portfolio(D(10_000), "USD"), clock=env.clock)
    await oms2.restore()
    assert env.store.get(o.client_order_id).status == "CANCELED"
    assert not oms2.open


async def test_unknown_order_event_is_ignored(env):
    await env.oms.on_update(OrderUpdate("nope", "FILLED"))


async def test_reconciler_trips_on_mismatch(env):
    await env.broker.on_price("AAPL", D(100), T0)
    await env.oms.submit(buy(), env.acct())
    env.ledger.cash += 1  # 장부만 틀어짐
    rep = await Reconciler(env.broker, env.ledger, env.kill, ["AAPL"]).run()
    assert not rep.ok and "현금" in rep.mismatches[0]
    assert env.kill.active


async def test_client_order_id_format_and_uniqueness_across_restarts(env):
    cid = env.oms.new_client_order_id(T0)
    assert cid == "sma-261208003000-1"
    long = OrderManager("a" * 16, env.broker, env.store, env.risk, env.kill, env.ledger)
    for _ in range(10000):
        cid = long.new_client_order_id(T0)
    assert len(cid) <= 36
    # 재시작(새 OMS, seq 1부터) 직후 같은 초에도 DB 에 있는 ID 는 건너뛴다
    run1 = OrderManager("re", env.broker, env.store, env.risk, env.kill, env.ledger, clock=env.clock)
    first = await run1.submit(buy(), env.acct())
    assert first.client_order_id == "re-261208003000-1"
    run2 = OrderManager("re", env.broker, env.store, env.risk, env.kill, env.ledger, clock=env.clock)
    assert run2.new_client_order_id(env.clock()) == "re-261208003000-2"


async def test_paper_broker_rejects_opposite_pending():
    pf = Portfolio(D(1000), "USD")
    pf.apply_fill(__import__("stockbot.domain", fromlist=["Fill"]).Fill("AAPL", "BUY", D(2), D(10), T0))
    b = PaperBroker(pf, CostModel(), session=Session(False))
    from stockbot.oms.state import ManagedOrder

    def mo(cid, side):
        return ManagedOrder(cid, "s", "paper", "AAPL", side, "MARKET", D(1), T0, T0)

    await b.submit(mo("a", "BUY"))
    with pytest.raises(BrokerRejected, match="opposite"):
        await b.submit(mo("b", "SELL"))
    assert await b.fetch_order(mo("a", "BUY")) is not None
    await b.cancel(mo("a", "BUY"))
    assert await b.fetch_order(mo("a", "BUY")) is None


def test_order_store_paper_account_and_reset(env):
    acc = env.store.create_paper_account("sma", "USD", D(5000), T0)
    assert env.store.paper_account("sma") == acc
    env.store.reset_paper("sma")
    assert env.store.paper_account("sma") is None
    assert env.store.count_since("paper", "sma", T0) == 0
