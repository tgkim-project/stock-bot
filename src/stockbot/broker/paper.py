"""페이퍼 브로커: 실제 시세로 가상 체결한다. 토스 주문 API 를 절대 호출하지 않는다.

- 체결 기준가: 웹소켓 체결가(없으면 완성 봉 종가). 가격이 max_price_age 보다 오래됐으면 체결하지 않는다.
- 장 운영 시간에만 체결. 장 밖에서 받은 주문은 열린 채로 있다가 장이 열리고 첫 시세에 체결된다.
- MARKET: 기준가 ± 슬리피지. LIMIT: 기준가가 지정가에 닿으면 기준가로 (지정가보다 불리하지 않게).
- 전량 체결만 (부분 체결 없음). 수수료·세금은 CostModel.
- 실제 브로커처럼 거부: 매도 가능 수량 부족, 매수 가능 금액 부족, 같은 종목 반대 방향 미체결 존재.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

from stockbot.broker.base import BrokerRejected, OrderUpdate, UpdateListener
from stockbot.clock import now_utc
from stockbot.domain import ZERO, Fill
from stockbot.execution.costs import CostModel
from stockbot.oms.state import ManagedOrder
from stockbot.portfolio import Portfolio

log = logging.getLogger(__name__)


class SessionGate(Protocol):
    async def is_open(self, symbol: str, now: datetime) -> bool: ...


class PaperBroker:
    name = "paper"

    def __init__(
        self,
        portfolio: Portfolio,
        costs: CostModel,
        *,
        session: SessionGate,
        clock: Callable[[], datetime] = now_utc,
        max_price_age: timedelta = timedelta(minutes=5),
    ) -> None:
        self.portfolio = portfolio
        self.costs = costs
        self._session = session
        self._clock = clock
        self._max_age = max_price_age
        self._orders: dict[str, ManagedOrder] = {}
        self._last: dict[str, tuple[Decimal, datetime]] = {}
        self._listener: UpdateListener | None = None
        self._seq = 0

    def set_listener(self, listener: UpdateListener) -> None:
        self._listener = listener

    async def _emit(self, update: OrderUpdate) -> None:
        if self._listener is not None:
            await self._listener(update)

    def last_price(self, symbol: str) -> Decimal | None:
        p = self._last.get(symbol)
        return p[0] if p else None

    def _open(self, symbol: str) -> list[ManagedOrder]:
        return [o for o in self._orders.values() if o.symbol == symbol]

    def _reserved_cash(self) -> Decimal:
        total = ZERO
        for o in self._orders.values():
            if o.side == "BUY":
                ref = o.limit_price or self.last_price(o.symbol) or ZERO
                total += self.costs.buy_cost_per_share(ref) * o.remaining
        return total

    # ── 주문 ──────────────────────────────────────────────
    async def submit(self, order: ManagedOrder) -> str:
        if any(o.side != order.side for o in self._open(order.symbol)):
            raise BrokerRejected("opposite-pending-order-exists: 같은 종목 반대 방향 미체결 주문이 있습니다")
        if order.side == "SELL":
            pending = sum((o.remaining for o in self._open(order.symbol) if o.side == "SELL"), ZERO)
            sellable = self.portfolio.position_qty(order.symbol) - pending
            if order.quantity > sellable:
                raise BrokerRejected(f"매도 가능 수량 부족: 가능 {sellable}, 주문 {order.quantity}")
        else:
            ref = order.limit_price or self.last_price(order.symbol)
            if ref is not None:
                need = self.costs.buy_cost_per_share(ref) * order.quantity
                available = self.portfolio.cash - self._reserved_cash()
                if need > available:
                    raise BrokerRejected(f"매수 가능 금액 부족: 필요 {need:.2f}, 가능 {available:.2f}")

        self._seq += 1
        boid = f"paper-{self._seq}"
        mine = dataclasses.replace(order, broker_order_id=boid, status="PENDING", extra={})
        self._orders[order.client_order_id] = mine
        await self._emit(OrderUpdate(order.client_order_id, "PENDING", boid))
        await self._try_fill(mine)
        return boid

    async def cancel(self, order: ManagedOrder) -> None:
        mine = self._orders.pop(order.client_order_id, None)
        if mine is not None:
            await self._emit(OrderUpdate(order.client_order_id, "CANCELED", mine.broker_order_id, message="취소"))

    async def fetch_order(self, order: ManagedOrder) -> OrderUpdate | None:
        mine = self._orders.get(order.client_order_id)
        if mine is None:
            return None
        return OrderUpdate(order.client_order_id, mine.status, mine.broker_order_id)

    async def positions(self) -> dict[str, Decimal]:
        return {s: p.quantity for s, p in self.portfolio.positions.items()}

    async def cash(self) -> Decimal:
        return self.portfolio.cash

    # ── 시세 → 체결 ───────────────────────────────────────
    async def on_price(self, symbol: str, price: Decimal, ts: datetime) -> None:
        prev = self._last.get(symbol)
        if prev is None or ts >= prev[1]:
            self._last[symbol] = (price, ts)
        for o in list(self._open(symbol)):
            await self._try_fill(o)

    def _fill_price(self, o: ManagedOrder, ref: Decimal) -> Decimal | None:
        if o.order_type == "MARKET":
            return self.costs.fill_price(o.side, ref)
        limit = o.limit_price
        assert limit is not None
        if o.side == "BUY":
            return ref if ref <= limit else None
        return ref if ref >= limit else None

    async def _try_fill(self, o: ManagedOrder) -> None:
        if o.client_order_id not in self._orders:
            return
        last = self._last.get(o.symbol)
        if last is None:
            return
        ref, ts = last
        now = self._clock()
        if now - ts > self._max_age:
            return
        if not await self._session.is_open(o.symbol, now):
            return
        price = self._fill_price(o, ref)
        if price is None:
            return
        qty = o.remaining
        notional = qty * price
        fill = Fill(
            symbol=o.symbol,
            side=o.side,
            quantity=qty,
            price=price,
            ts=now,
            commission=self.costs.commission(notional),
            tax=self.costs.tax(o.side, notional),
            order_id=o.client_order_id,
        )
        if o.side == "BUY" and fill.gross + fill.fees > self.portfolio.cash:
            del self._orders[o.client_order_id]
            await self._emit(OrderUpdate(o.client_order_id, "REJECTED", o.broker_order_id, message="체결 시점 현금 부족"))
            return
        del self._orders[o.client_order_id]
        self.portfolio.apply_fill(fill)
        o.record_fill(qty, price)
        log.info("[페이퍼 체결] %s %s %s @ %s", o.side, o.symbol, qty, price)
        await self._emit(OrderUpdate(o.client_order_id, "FILLED", o.broker_order_id, fill=fill))
