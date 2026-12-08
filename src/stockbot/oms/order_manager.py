"""주문 관리자 (OMS).

submit 흐름:
  1. 같은 종목의 열린 주문을 먼저 취소하고 취소 확인을 기다린다
     (토스는 반대 방향 미체결이 있으면 409 opposite-pending-order-exists. 같은 방향은 새 목표로 교체).
  2. 리스크 검사. 걸리면 주문하지 않는다.
  3. DB 에 먼저 기록 (write-ahead, 상태 NEW).
  4. 브로커 전송 → PENDING. 거부면 REJECTED (연속 N회면 킬스위치). 결과를 모르면 UNKNOWN + 킬스위치.

체결은 브로커 이벤트(on_update)로만 반영한다: 주문 기록 → 체결 기록 → 장부(ledger) → 전략 on_fill.
clientOrderId = {전략}-{YYMMDDHHMMSS}-{seq} (≤36자, 토스 멱등키 규칙 [A-Za-z0-9_-]).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal

from stockbot.broker.base import Broker, BrokerRejected, OrderUpdate
from stockbot.clock import KST, now_utc
from stockbot.domain import ZERO, Fill, OrderRequest
from stockbot.oms.state import ManagedOrder
from stockbot.portfolio import Portfolio
from stockbot.risk.kill_switch import KillSwitch
from stockbot.risk.manager import AccountSnapshot, RiskManager
from stockbot.storage.orders import OrderStore

log = logging.getLogger(__name__)

FillCallback = Callable[[Fill], Awaitable[None] | None]


class OrderManager:
    def __init__(
        self,
        strategy: str,
        broker: Broker,
        store: OrderStore,
        risk: RiskManager,
        kill: KillSwitch,
        ledger: Portfolio,
        *,
        clock: Callable[[], datetime] = now_utc,
        cancel_timeout: float = 10.0,
        on_fill: FillCallback | None = None,
        max_consecutive_errors: int | None = None,
    ) -> None:
        self.strategy = strategy
        self.broker = broker
        self.store = store
        self.risk = risk
        self.kill = kill
        self.ledger = ledger
        self._clock = clock
        self._cancel_timeout = cancel_timeout
        self.on_fill = on_fill
        self.open: dict[str, ManagedOrder] = {}
        self._done: dict[str, asyncio.Event] = {}
        self._seq = 0
        self.last_rejection: str | None = None
        self.submitted = 0
        self.max_consecutive_errors = max_consecutive_errors
        self.consecutive_errors = 0  # 브로커가 거부한 주문이 연속 몇 건인지
        broker.set_listener(self.on_update)

    # ── 조회 ──────────────────────────────────────────────
    def open_orders(self, symbol: str | None = None) -> list[ManagedOrder]:
        return [o for o in self.open.values() if symbol is None or o.symbol == symbol]

    def open_buy_value(self, prices: dict[str, Decimal]) -> Decimal:
        total = ZERO
        for o in self.open.values():
            if o.side == "BUY":
                total += o.remaining * (o.limit_price or prices.get(o.symbol, ZERO))
        return total

    def new_client_order_id(self, now: datetime) -> str:
        stamp = f"{now.astimezone(KST):%y%m%d%H%M%S}"
        for _ in range(9999):
            self._seq = self._seq % 9999 + 1
            cid = f"{self.strategy}-{stamp}-{self._seq}"
            assert len(cid) <= 36, cid
            if self.store.get(cid) is None:  # 재시작 직후 같은 초에 만든 ID 와 겹치지 않게
                return cid
        raise RuntimeError("주문 ID 를 만들 수 없습니다 (같은 초에 주문이 너무 많음)")

    # ── 시작 시 복구 ──────────────────────────────────────
    async def restore(self) -> None:
        """DB 에 열린 상태로 남은 주문을 브로커 상태로 맞춘다."""
        for o in self.store.load_open(self.broker.name, self.strategy):
            # 먼저 열린 주문으로 올린다: 실거래 브로커는 fetch_order 중에 놓친 체결을 리스너로 보낸다
            self.open[o.client_order_id] = o
            snap = await self.broker.fetch_order(o)
            if o.client_order_id not in self.open:
                continue  # 그 사이 체결·취소로 닫힘
            if snap is None:
                o.status = "CANCELED"
                o.error = (o.error + "; " if o.error else "") + "재시작 시 브로커에 없는 주문"
                self._finish(o)
                log.warning("열린 주문 정리 (브로커에 없음): %s", o.client_order_id)
            elif snap.status != o.status or snap.fill is not None:
                await self.on_update(snap)

    # ── 주문 ──────────────────────────────────────────────
    async def submit(self, req: OrderRequest, acct: AccountSnapshot) -> ManagedOrder | None:
        self.last_rejection = None
        for o in self.open_orders(req.symbol):
            if not await self.cancel(o):
                self.last_rejection = f"기존 주문 취소 확인 실패: {o.client_order_id}"
                log.warning(self.last_rejection)
                return None

        decision = await self.risk.check(req, acct)
        if not decision.ok:
            self.last_rejection = decision.reason
            log.warning("주문 안 함 (리스크): %s %s %s - %s", req.side, req.symbol, req.quantity, decision.reason)
            return None

        now = self._clock()
        o = ManagedOrder(
            client_order_id=self.new_client_order_id(now),
            strategy=self.strategy,
            broker=self.broker.name,
            symbol=req.symbol,
            side=req.side,
            order_type=req.order_type,
            quantity=req.quantity,
            limit_price=req.limit_price,
            reason=req.reason,
            created_at=now,
            updated_at=now,
        )
        self.store.insert(o)  # write-ahead
        self.open[o.client_order_id] = o
        self.risk.record(now)
        self.submitted += 1
        log.info("주문 전송: %s %s %s %s (%s)", o.client_order_id, o.side, o.symbol, o.quantity, o.reason)
        try:
            boid = await self.broker.submit(o)
        except BrokerRejected as e:
            o.status = "REJECTED"
            o.error = str(e)
            self._finish(o)
            self.last_rejection = str(e)
            log.warning("주문 거부 (브로커): %s - %s", o.client_order_id, e)
            self.consecutive_errors += 1
            limit = self.max_consecutive_errors
            if limit is not None and self.consecutive_errors >= limit and not self.kill.active:
                self.kill.trip(f"브로커 주문 거부 {self.consecutive_errors}회 연속 (마지막: {e})")
            return o
        except Exception as e:  # 결과를 알 수 없다 → 멈춘다
            o.status = "UNKNOWN"
            o.error = f"{type(e).__name__}: {e}"
            o.updated_at = self._clock()
            self.store.update(o)
            self.kill.trip(f"주문 전송 결과 불명 {o.client_order_id}: {o.error}")
            return o
        self.consecutive_errors = 0
        if o.broker_order_id is None:
            o.broker_order_id = boid
        if o.status == "NEW":
            o.status = "PENDING"
        o.updated_at = self._clock()
        self.store.update(o)
        return o

    async def cancel(self, o: ManagedOrder) -> bool:
        """취소 요청 후 확인(CANCELED/FILLED 등 종료 상태)까지 기다린다."""
        if not o.is_open:
            return True
        ev = self._done.setdefault(o.client_order_id, asyncio.Event())
        await self.broker.cancel(o)
        if not o.is_open:
            return True
        try:
            await asyncio.wait_for(ev.wait(), self._cancel_timeout)
        except TimeoutError:
            return False
        return True

    async def cancel_all(self) -> None:
        for o in list(self.open.values()):
            await self.cancel(o)

    async def resync(self) -> None:
        """웹소켓 재연결 등으로 이벤트를 놓쳤을 수 있을 때 브로커 상태로 맞춘다."""
        for o in list(self.open.values()):
            if o.client_order_id not in self.open:
                continue
            snap = await self.broker.fetch_order(o)
            if snap is not None and o.client_order_id in self.open and (snap.status != o.status or snap.fill is not None):
                await self.on_update(snap)

    # ── 브로커 이벤트 ─────────────────────────────────────
    async def on_update(self, u: OrderUpdate) -> None:
        o = self.open.get(u.client_order_id)
        if o is None:
            log.error("모르는(이미 닫힌) 주문 이벤트 무시: %s %s", u.client_order_id, u.status)
            return
        if u.broker_order_id and not o.broker_order_id:
            o.broker_order_id = u.broker_order_id
        if u.fill is not None:
            fill = u.fill
            o.record_fill(fill.quantity, fill.price)
            self.store.add_fill(fill, client_order_id=o.client_order_id, broker=self.broker.name, strategy=self.strategy)
            self.ledger.apply_fill(fill)
            log.info("체결: %s %s %s %s @ %s", o.client_order_id, fill.side, fill.symbol, fill.quantity, fill.price)
            if self.on_fill is not None:
                res = self.on_fill(fill)
                if inspect.isawaitable(res):
                    await res
        elif u.status in ("CANCELED", "REJECTED"):
            o.status = u.status
            if u.message:
                o.error = u.message
        elif u.status in ("PENDING", "PARTIAL_FILLED") and o.status in ("NEW", "UNKNOWN"):
            o.status = u.status
        o.updated_at = self._clock()
        if o.is_open:
            self.store.update(o)
        else:
            self._finish(o)

    def _finish(self, o: ManagedOrder) -> None:
        o.updated_at = self._clock()
        self.store.update(o)
        self.open.pop(o.client_order_id, None)
        ev = self._done.pop(o.client_order_id, None)
        if ev is not None:
            ev.set()
