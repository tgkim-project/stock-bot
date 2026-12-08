"""TossBroker — 토스 주문 API 는 respx 가짜 서버로만 부른다 (실제 주문 없음)."""

import json
from datetime import datetime, timedelta
from decimal import Decimal as D

import httpx
import pytest

from stockbot.broker.base import BrokerRejected, BrokerUnavailable, OrderUpdate
from stockbot.broker.toss import TossBroker
from stockbot.clock import KST
from stockbot.oms.state import ManagedOrder

from tests.conftest import load_fixture

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=KST)
OID = "oid-AAAA-1111"


def mo(cid="t-261208100000-1", *, qty="10", price="70000", side="BUY", boid=None, filled="0", avg=None,
       status="NEW", created=NOW):
    return ManagedOrder(
        client_order_id=cid, strategy="t", broker="toss", symbol="005930", side=side, order_type="LIMIT",
        quantity=D(qty), limit_price=D(price), created_at=created, updated_at=created, status=status,
        broker_order_id=boid, filled_qty=D(filled), avg_fill_price=D(avg) if avg else None,
    )


def snap(oid=OID, status="PENDING", filled="0", amount=None, commission=None, tax=None, *, qty="10",
         price="70000", side="BUY", ordered="2026-12-08T10:00:01+09:00", filled_at=None):
    ex = {"filledQuantity": filled, "averageFilledPrice": None, "filledAmount": amount,
          "commission": commission, "tax": tax}
    if filled_at:
        ex["filledAt"] = filled_at
    return {"orderId": oid, "symbol": "005930", "side": side, "orderType": "LIMIT", "timeInForce": "DAY",
            "status": status, "price": price, "quantity": qty, "currency": "KRW", "orderedAt": ordered,
            "canceledAt": None, "execution": ex}


def ws(event, order):
    return "personal:order:1", {"event": event, "accountSeq": "1", "order": order}


def err(status, code, message="x"):
    return httpx.Response(status, json={"error": {"requestId": "r", "code": code, "message": message}})


class Clock:
    def __init__(self):
        self.t = NOW + timedelta(seconds=1)

    def __call__(self):
        return self.t


@pytest.fixture
def broker(toss, fake_time):
    b = TossBroker(toss.rest, currency="KRW", clock=Clock(), sleep=fake_time.sleep, monotonic=fake_time.monotonic)
    b.updates = []

    async def listen(u: OrderUpdate):
        b.updates.append(u)

    b.set_listener(listen)
    return b


async def test_submit_sends_idempotent_limit_order(broker, api):
    route = api.post("/api/v1/orders").respond(json={"result": {"orderId": OID, "clientOrderId": "t-261208100000-1"}})
    assert await broker.submit(mo()) == OID
    req = route.calls.last.request
    assert req.headers["X-Tossinvest-Account"] == "1"
    assert json.loads(req.content) == {
        "clientOrderId": "t-261208100000-1", "symbol": "005930", "side": "BUY", "orderType": "LIMIT",
        "timeInForce": "DAY", "quantity": "10", "price": "70000",
    }


async def test_cumulative_fills_become_incremental(broker, api):
    api.post("/api/v1/orders").respond(json={"result": {"orderId": OID}})
    await broker.submit(mo())
    await broker.on_ws(*ws("PENDING", snap()))
    await broker.on_ws(*ws("PARTIAL_FILL", snap(status="PARTIAL_FILLED", filled="3", amount="210000", commission="31")))
    await broker.on_ws(*ws("FILL", snap(status="FILLED", filled="10", amount="700700", commission="105", tax="0")))
    await broker.on_ws(*ws("FILL", snap(status="FILLED", filled="10", amount="700700", commission="105")))  # 중복

    fills = [u.fill for u in broker.updates if u.fill]
    assert [(f.quantity, f.price, f.commission) for f in fills] == [(D(3), D(70000), D(31)), (D(7), D(70100), D(74))]
    assert [u.status for u in broker.updates] == ["PARTIAL_FILLED", "FILLED"]  # PENDING 은 submit 이 이미 반영
    assert all(u.client_order_id == "t-261208100000-1" and u.broker_order_id == OID for u in broker.updates)


async def test_event_before_post_response_is_kept_and_applied(broker, api):
    # 체결 이벤트가 주문 생성 응답보다 먼저 도착
    await broker.on_ws(*ws("FILL", snap(status="FILLED", filled="10", amount="700000", commission="100")))
    assert broker.updates == []
    api.post("/api/v1/orders").respond(json={"result": {"orderId": OID}})
    await broker.submit(mo())
    [u] = broker.updates
    assert u.status == "FILLED" and u.fill.quantity == 10 and u.fill.price == 70000


async def test_unknown_order_events_are_counted_as_foreign(broker, api, fake_time):
    await broker.on_ws(*ws("PENDING", snap(oid="someone-else")))
    fake_time.now += 200
    await broker.on_ws(*ws("PENDING", snap(oid="another")))
    assert broker.foreign_events == 1 and broker.updates == []


@pytest.mark.parametrize(
    ("status", "code"),
    [(422, "insufficient-buying-power"), (400, "invalid-request"), (409, "opposite-pending-order-exists"),
     (422, "order-hours-closed")],
)
async def test_definite_rejections(broker, api, status, code):
    api.post("/api/v1/orders").mock(return_value=err(status, code, "거부"))
    with pytest.raises(BrokerRejected, match=code):
        await broker.submit(mo())


async def test_request_in_progress_retries_same_body(broker, api):
    route = api.post("/api/v1/orders").mock(side_effect=[
        err(409, "request-in-progress"), httpx.Response(200, json={"result": {"orderId": OID}}),
    ])
    assert await broker.submit(mo()) == OID
    bodies = [c.request.content for c in route.calls]
    assert len(bodies) == 2 and bodies[0] == bodies[1]


async def test_server_errors_retry_same_client_order_id_then_unknown(broker, api):
    route = api.post("/api/v1/orders").mock(return_value=err(500, "internal-error"))
    with pytest.raises(BrokerUnavailable):
        await broker.submit(mo())
    bodies = {c.request.content for c in route.calls}
    assert route.call_count == 4 and len(bodies) == 1  # 최초 + 재시도 3회, 모두 같은 멱등키·본문


async def test_network_error_is_unknown(broker, api):
    api.post("/api/v1/orders").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(BrokerUnavailable):
        await broker.submit(mo())


async def test_idempotency_conflict_is_unknown(broker, api):
    api.post("/api/v1/orders").mock(return_value=err(409, "idempotency-key-conflict"))
    with pytest.raises(BrokerUnavailable):
        await broker.submit(mo())


async def test_cancel_with_partial_fill_confirms_via_original_order(broker, api):
    api.post("/api/v1/orders").respond(json={"result": {"orderId": OID}})
    o = mo()
    await broker.submit(o)
    o.broker_order_id = OID
    cancel = api.post(f"/api/v1/orders/{OID}/cancel").respond(json={"result": {"orderId": "cancel-1"}})
    api.get(f"/api/v1/orders/{OID}").respond(
        json={"result": snap(status="CANCELED", filled="3", amount="210000", commission="31")}
    )
    await broker.cancel(o)
    assert json.loads(cancel.calls.last.request.content) == {}
    assert [(u.status, u.fill.quantity if u.fill else None) for u in broker.updates] == [
        ("PARTIAL_FILLED", D(3)), ("CANCELED", None)
    ]
    # 취소 주문(새 orderId) 이벤트가 늦게 와도 다시 반영하지 않는다
    await broker.on_ws(*ws("CANCELED", snap(oid="cancel-1", status="CANCELED")))
    assert len(broker.updates) == 2


async def test_cancel_already_filled(broker, api):
    api.post("/api/v1/orders").respond(json={"result": {"orderId": OID}})
    o = mo()
    await broker.submit(o)
    api.post(f"/api/v1/orders/{OID}/cancel").mock(return_value=err(409, "already-filled"))
    api.get(f"/api/v1/orders/{OID}").respond(json={"result": snap(status="FILLED", filled="10", amount="700000")})
    await broker.cancel(o)
    [u] = broker.updates
    assert u.status == "FILLED" and u.fill.quantity == 10


async def test_restore_after_restart_emits_missed_fill(broker, api):
    # 재시작 전 3주 체결이 DB 에 있음. 그 사이 나머지 7주 체결
    o = mo(boid=OID, filled="3", avg="70000", status="PARTIAL_FILLED")
    api.get(f"/api/v1/orders/{OID}").respond(
        json={"result": snap(status="FILLED", filled="10", amount="700700", commission="100", tax="0")}
    )
    u = await broker.fetch_order(o)
    assert u.status == "FILLED" and u.fill is None
    [f] = [x.fill for x in broker.updates]
    assert f.quantity == 7 and f.price == 70100 and f.commission == D(70)  # 100 - 100*3/10


async def test_fetch_order_not_found(broker, api):
    api.get(f"/api/v1/orders/{OID}").mock(return_value=err(404, "order-not-found"))
    assert await broker.fetch_order(mo(boid=OID, status="PENDING")) is None


async def test_recover_unknown_order_by_matching(broker, api):
    o = mo(status="UNKNOWN")
    api.get("/api/v1/orders").mock(side_effect=lambda req: httpx.Response(200, json={"result": {
        "orders": [snap(oid="match-1")] if req.url.params["status"] == "OPEN" else
        [snap(oid="other", ordered="2026-12-08T09:00:00+09:00"), snap(oid="other2", qty="5")],
        "nextCursor": None,
    }}))
    u = await broker.fetch_order(o)
    assert u.status == "PENDING" and u.broker_order_id == "match-1"


async def test_recover_unknown_ambiguous_stays_unknown(broker, api):
    api.get("/api/v1/orders").respond(json={"result": {"orders": [snap(oid="a"), snap(oid="b")], "nextCursor": None}})
    u = await broker.fetch_order(mo(status="UNKNOWN"))
    assert u.status == "UNKNOWN" and u.broker_order_id is None


async def test_recover_unknown_absent_after_window_is_gone(broker, api):
    api.get("/api/v1/orders").respond(json={"result": {"orders": [], "nextCursor": None}})
    assert (await broker.fetch_order(mo(status="UNKNOWN"))).status == "UNKNOWN"  # 아직 10분 안
    old = mo(cid="t-261208093000-1", status="UNKNOWN", created=NOW - timedelta(minutes=30))
    assert await broker.fetch_order(old) is None


async def test_positions_and_cash(broker, api):
    api.get("/api/v1/holdings").respond(json=load_fixture("holdings"))
    api.get("/api/v1/buying-power").respond(json=load_fixture("buying_power"))
    pos = await broker.positions()
    assert pos["005930"] == D(100)
    assert await broker.cash() == D(5_000_000)


async def test_create_order_validates_before_sending(toss, api):
    route = api.post("/api/v1/orders")
    with pytest.raises(ValueError):
        await toss.rest.create_order(client_order_id="bad id!", symbol="005930", side="BUY", order_type="LIMIT",
                                     quantity=D(1), price=D(70000))
    with pytest.raises(ValueError):
        await toss.rest.create_order(client_order_id="ok-1", symbol="005930", side="BUY", order_type="MARKET",
                                     quantity=D(1), price=D(70000))
    with pytest.raises(ValueError):
        await toss.rest.create_order(client_order_id="ok-1", symbol="005930", side="BUY", order_type="LIMIT",
                                     quantity=D(1))
    assert not route.called
