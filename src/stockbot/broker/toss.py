"""토스 실거래 브로커. **이 클래스의 submit/cancel 은 실제 돈이 움직이는 주문을 낸다.**

실거래 실행(`stockbot live`, 설정 live.enabled + --i-understand-real-money)에서만 만든다.

주문 상태의 진실은 토스다:
  - 주문 이벤트(웹소켓 personal:order)와 주문 조회(GET /orders/{orderId}) 스냅샷을 같은 방식으로 반영한다.
  - 토스 주문·이벤트에는 clientOrderId 가 없다 → 주문 생성 응답의 orderId 로 우리 주문을 찾는다.
    이벤트가 생성 응답보다 먼저 올 수 있어 모르는 orderId 이벤트는 잠시 보관했다가 매핑되면 반영한다.
  - 체결 수량·금액·수수료는 누적값 → 직전 반영분과의 차이를 체결 1건(Fill)으로 낸다.
  - 취소는 새 orderId(취소 주문)를 받는다. 그 이벤트는 원주문을 다시 조회해 확인한다.

전송 실패 처리:
  - 400/422/409(진행 중 제외)/429 등 '처리 안 됨'이 확실한 응답 → BrokerRejected.
  - 409 request-in-progress → 잠시 후 같은 clientOrderId·본문으로 재전송 (멱등).
  - 5xx·네트워크 → HTTP 계층이 같은 본문으로 재전송(멱등키 10분). 그래도 모르면 BrokerUnavailable
    → OMS 가 UNKNOWN + 킬스위치. 이후 fetch_order 가 같은 종목·방향·수량·가격의 주문을 찾아 맞춘다.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from stockbot.broker.base import BrokerRejected, BrokerUnavailable, OrderUpdate, UpdateListener
from stockbot.clock import now_utc
from stockbot.domain import ZERO, Fill
from stockbot.oms.state import TOSS_STATUS_MAP, ManagedOrder, OrderStatus
from stockbot.toss.errors import (
    RateLimitError,
    TossAuthError,
    TossBadRequestError,
    TossBusinessError,
    TossConflictError,
    TossError,
    TossForbiddenError,
    TossNotFoundError,
)
from stockbot.toss.models import Order
from stockbot.toss.rest import TossRestClient

log = logging.getLogger(__name__)

ORDER_CHANNEL = "personal:order"
IDEMPOTENCY_WINDOW = timedelta(minutes=10)  # 토스 clientOrderId 멱등 보장 기간
_EARLY_EVENT_TTL = 120.0  # 모르는 orderId 이벤트 보관 시간 (초)
_EARLY_EVENT_MAX = 200
_TERMINAL_TOSS = {"FILLED", "CANCELED", "REJECTED"}


@dataclass
class _Tracked:
    """브로커가 아는 우리 주문 한 건 (누적 체결 기준값 포함)."""

    client_order_id: str
    symbol: str
    side: str
    quantity: Decimal
    order_id: str | None = None  # 원주문 orderId
    aliases: set[str] = field(default_factory=set)  # 취소 주문 등 같은 주문을 가리키는 다른 orderId
    filled_qty: Decimal = ZERO
    filled_amount: Decimal = ZERO
    commission: Decimal = ZERO
    tax: Decimal = ZERO
    cost_known: bool = True  # 재시작으로 이전 체결의 누적 비용을 모르면 False
    status: OrderStatus = "NEW"
    closed: bool = False


def _rejected(e: TossError) -> BrokerRejected:
    return BrokerRejected(f"{e.code or e.status}: {e.message}")


class TossBroker:
    name = "toss"

    def __init__(
        self,
        rest: TossRestClient,
        *,
        currency: str,
        clock: Callable[[], datetime] = now_utc,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        in_progress_retries: int = 3,
        cancel_confirm_polls: int = 3,
        cancel_confirm_interval: float = 1.0,
    ) -> None:
        self.rest = rest
        self.currency = currency
        self._clock = clock
        self._sleep = sleep
        self._monotonic = monotonic
        self._in_progress_retries = in_progress_retries
        self._cancel_polls = cancel_confirm_polls
        self._cancel_interval = cancel_confirm_interval
        self._listener: UpdateListener | None = None
        self._orders: dict[str, _Tracked] = {}  # client_order_id →
        self._by_order_id: dict[str, str] = {}  # toss orderId(원주문·취소 주문) → client_order_id
        self._early: dict[str, list[tuple[float, str, Order]]] = {}  # 모르는 orderId 이벤트 보관
        self._lock = asyncio.Lock()
        self.foreign_events = 0  # 봇이 낸 주문이 아닌 것으로 판단한 주문 수 (사용자가 직접 낸 주문 등)

    def set_listener(self, listener: UpdateListener) -> None:
        self._listener = listener

    # ── 주문 ──────────────────────────────────────────────
    async def submit(self, order: ManagedOrder) -> str:
        if order.order_type == "LIMIT" and order.limit_price is None:
            raise BrokerRejected("지정가 주문에 가격이 없습니다")
        t = self._track(order)
        attempt = 0
        while True:
            try:
                ack = await self.rest.create_order(
                    client_order_id=order.client_order_id,
                    symbol=order.symbol,
                    side=order.side,
                    order_type=order.order_type,
                    quantity=order.quantity,
                    price=order.limit_price if order.order_type == "LIMIT" else None,
                )
                break
            except TossConflictError as e:
                if e.code == "request-in-progress" and attempt < self._in_progress_retries:
                    attempt += 1
                    await self._sleep(0.5 * attempt)
                    continue
                if e.code in ("request-in-progress", "idempotency-key-conflict"):
                    # 같은 clientOrderId 의 주문이 처리 중이거나 이미 있다 → 결과 모름
                    raise BrokerUnavailable(f"{e.code}: {e.message}") from e
                raise _rejected(e) from e
            except (TossBadRequestError, TossBusinessError, TossNotFoundError, TossForbiddenError,
                    TossAuthError, RateLimitError) as e:
                raise _rejected(e) from e  # 처리되지 않았음이 확실한 응답
            except TossError as e:  # 5xx, 네트워크 등 → 주문이 들어갔는지 모른다
                raise BrokerUnavailable(str(e)) from e
            except ValidationError as e:  # 200 이지만 응답 모양이 다름 → 주문은 들어갔을 수 있다
                raise BrokerUnavailable(f"주문 응답 해석 실패: {e}") from e

        log.info("주문 접수: %s → orderId %s…", order.client_order_id, ack.order_id[:12])
        await self._bind(t, ack.order_id)
        return ack.order_id

    async def cancel(self, order: ManagedOrder) -> None:
        t = self._orders.get(order.client_order_id) or self._track(order)
        oid = order.broker_order_id or t.order_id
        if oid is None:
            log.warning("orderId 를 모르는 주문은 취소할 수 없습니다 (상태 확인 필요): %s", order.client_order_id)
            return
        if t.order_id is None:
            await self._bind(t, oid)
        try:
            cancel_id = await self.rest.cancel_order(oid)
        except TossConflictError as e:  # already-canceled / -filled / -rejected / -processing / -modified
            log.info("취소 불필요/진행 중 (%s): %s", e.code, order.client_order_id)
        except TossError as e:
            log.warning("취소 요청 실패: %s - %s", order.client_order_id, e)
        else:
            self._alias(t, cancel_id)
        # 확정은 이벤트로 오지만, 놓쳤을 때를 대비해 원주문을 몇 번 조회한다
        for i in range(self._cancel_polls):
            if t.closed:
                return
            await self._sleep(self._cancel_interval * (i + 1))
            if t.closed:
                return
            await self.refresh(order.client_order_id)

    async def fetch_order(self, order: ManagedOrder) -> OrderUpdate | None:
        """브로커 상태로 맞춘다. 새 체결·종료는 리스너로 먼저 내보내고, 현재 상태를 돌려준다."""
        t = self._orders.get(order.client_order_id) or self._track(order)
        if t.order_id is None and order.broker_order_id:
            await self._bind(t, order.broker_order_id)
        if t.order_id is None:
            return await self._recover_unknown(order, t)
        try:
            snap = await self.rest.order(t.order_id)
        except TossNotFoundError:
            return None
        async with self._lock:
            await self._apply(t, snap)
        return OrderUpdate(t.client_order_id, t.status, t.order_id)

    async def refresh(self, client_order_id: str) -> None:
        t = self._orders.get(client_order_id)
        if t is None or t.order_id is None or t.closed:
            return
        try:
            snap = await self.rest.order(t.order_id)
        except TossError as e:
            log.warning("주문 조회 실패: %s - %s", client_order_id, e)
            return
        async with self._lock:
            await self._apply(t, snap)

    async def positions(self) -> dict[str, Decimal]:
        h = await self.rest.holdings()
        out: dict[str, Decimal] = {}
        for item in h.items:
            out[item.symbol] = out.get(item.symbol, ZERO) + item.quantity
        return out

    async def cash(self) -> Decimal:
        bp = await self.rest.buying_power("USD" if self.currency == "USD" else "KRW")
        return bp.cash_buying_power

    # ── 웹소켓 주문 이벤트 ─────────────────────────────────
    async def on_ws(self, topic: str, data: dict[str, Any]) -> None:
        if not topic.startswith(ORDER_CHANNEL + ":"):
            return
        event = str(data.get("event", ""))
        try:
            snap = Order.model_validate(data.get("order") or {})
        except ValidationError as e:
            log.warning("주문 이벤트 해석 실패 (%s): %s", event, e)
            return
        cid = self._by_order_id.get(snap.order_id)
        if cid is None:
            self._keep_early(event, snap)
            return
        t = self._orders[cid]
        if snap.order_id != t.order_id:
            # 취소 주문 등 다른 orderId 의 이벤트 → 원주문을 조회해 확정한다
            log.info("연관 주문 이벤트 %s (%s) → 원주문 조회", event, cid)
            await self.refresh(cid)
            return
        async with self._lock:
            await self._apply(t, snap, event)

    # ── 내부 ──────────────────────────────────────────────
    def _track(self, order: ManagedOrder) -> _Tracked:
        t = _Tracked(
            client_order_id=order.client_order_id,
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            filled_qty=order.filled_qty,
            filled_amount=(order.avg_fill_price or ZERO) * order.filled_qty,
            cost_known=order.filled_qty == 0,
            status=order.status,
        )
        self._orders[order.client_order_id] = t
        return t

    async def _bind(self, t: _Tracked, order_id: str) -> None:
        """orderId 를 우리 주문에 연결하고, 먼저 와 있던 이벤트를 반영한다."""
        t.order_id = order_id
        self._by_order_id[order_id] = t.client_order_id
        early = self._early.pop(order_id, [])
        async with self._lock:
            for _, event, snap in early:
                await self._apply(t, snap, event)
            if not early and t.status in ("NEW", "UNKNOWN") and not t.closed:
                t.status = "PENDING"

    def _alias(self, t: _Tracked, order_id: str) -> None:
        t.aliases.add(order_id)
        self._by_order_id[order_id] = t.client_order_id
        self._early.pop(order_id, None)  # 먼저 온 취소 이벤트는 원주문 조회(cancel 의 확인 조회)로 대신한다

    def _keep_early(self, event: str, snap: Order) -> None:
        now = self._monotonic()
        for oid in [k for k, v in self._early.items() if now - v[-1][0] > _EARLY_EVENT_TTL]:
            self._early.pop(oid, None)
            self.foreign_events += 1
            log.info("봇 주문이 아닌 주문 이벤트로 판단 (orderId %s…)", oid[:12])
        if sum(len(v) for v in self._early.values()) >= _EARLY_EVENT_MAX:
            log.warning("모르는 주문 이벤트가 너무 많아 버립니다: %s %s", event, snap.symbol)
            return
        self._early.setdefault(snap.order_id, []).append((now, event, snap))

    async def _emit(self, update: OrderUpdate) -> None:
        if self._listener is not None:
            await self._listener(update)

    async def _apply(self, t: _Tracked, snap: Order, event: str = "") -> None:
        """누적 스냅샷 → (새 체결) + (상태 변화). self._lock 안에서 부른다."""
        if t.closed:
            return
        ex = snap.execution
        qty = ex.filled_quantity
        delta = qty - t.filled_qty
        if delta < 0:
            log.error("체결 수량이 줄었습니다 (무시): %s %s → %s", t.client_order_id, t.filled_qty, qty)
        elif delta > 0:
            fill = self._fill_from(t, snap, delta)
            t.filled_qty = qty
            t.status = "FILLED" if qty >= t.quantity else "PARTIAL_FILLED"
            await self._emit(OrderUpdate(t.client_order_id, t.status, t.order_id, fill=fill))
        elif not t.cost_known:
            # 재시작 후 처음 본 스냅샷, 새 체결 없음 → 지금까지의 누적값이 곧 기준값
            t.filled_amount = ex.filled_amount if ex.filled_amount is not None else t.filled_amount
            t.commission, t.tax, t.cost_known = ex.commission or ZERO, ex.tax or ZERO, True

        status = TOSS_STATUS_MAP.get(snap.status)
        if status is None:
            log.warning("모르는 토스 주문 상태 %s (이벤트 %s): %s", snap.status, event, t.client_order_id)
            return
        if snap.status in _TERMINAL_TOSS:
            t.closed = True
            if snap.status == "FILLED" and t.filled_qty >= t.quantity:
                t.status = "FILLED"
                return  # 체결 이벤트로 이미 닫혔다
            if snap.status == "FILLED":
                # 토스는 전량 체결이라는데 수량이 모자람 → 닫고, 잔고 대사가 차이를 잡는다
                log.error("FILLED 인데 체결 수량 %s < 주문 %s: %s", t.filled_qty, t.quantity, t.client_order_id)
                status = "CANCELED"
            t.status = status
            msg = f"토스 {snap.status}" + (f" ({event})" if event and event != snap.status else "")
            await self._emit(OrderUpdate(t.client_order_id, status, t.order_id, message=msg))
            return
        if t.status in ("NEW", "UNKNOWN") and status in ("PENDING", "PARTIAL_FILLED"):
            t.status = "PENDING" if t.filled_qty == 0 else "PARTIAL_FILLED"
            await self._emit(OrderUpdate(t.client_order_id, t.status, t.order_id))

    def _fill_from(self, t: _Tracked, snap: Order, delta: Decimal) -> Fill:
        ex = snap.execution
        if not t.cost_known and ex.filled_quantity > 0:
            # 재시작 전 체결분의 비용은 비례로 추정해 기준값으로 둔다
            ratio = t.filled_qty / ex.filled_quantity
            t.commission = (ex.commission or ZERO) * ratio
            t.tax = (ex.tax or ZERO) * ratio
            t.cost_known = True
        if ex.filled_amount is not None:
            total = ex.filled_amount
        elif ex.average_filled_price is not None:
            total = ex.average_filled_price * ex.filled_quantity
        else:
            raise BrokerUnavailable(f"체결 금액을 알 수 없습니다: {t.client_order_id}")
        amount = total - t.filled_amount
        t.filled_amount = total
        commission = (ex.commission or ZERO) - t.commission
        tax = (ex.tax or ZERO) - t.tax
        t.commission = max(ex.commission or ZERO, t.commission)
        t.tax = max(ex.tax or ZERO, t.tax)
        return Fill(
            symbol=t.symbol,
            side=t.side,  # type: ignore[arg-type]
            quantity=delta,
            price=amount / delta,
            ts=ex.filled_at or self._clock(),
            commission=max(commission, ZERO),
            tax=max(tax, ZERO),
            order_id=t.client_order_id,
        )

    async def _recover_unknown(self, order: ManagedOrder, t: _Tracked) -> OrderUpdate | None:
        """전송 결과를 모르는 주문: 같은 종목·방향·수량·가격으로 들어간 주문을 찾는다."""
        try:
            candidates = list((await self.rest.orders("OPEN")).orders)
            closed = await self.rest.orders("CLOSED", symbol=order.symbol, from_date=order.created_at.date(), limit=100)
            candidates += closed.orders
        except TossError as e:
            log.warning("결과 불명 주문 확인 실패: %s - %s", order.client_order_id, e)
            return OrderUpdate(order.client_order_id, "UNKNOWN")
        since = order.created_at - timedelta(seconds=5)
        unique = {
            c.order_id: c for c in candidates
            if c.order_id not in self._by_order_id
            and c.symbol == order.symbol
            and c.side == order.side
            and c.order_type == order.order_type
            and c.quantity == order.quantity
            and (order.limit_price is None or c.price == order.limit_price)
            and c.ordered_at >= since
        }
        if len(unique) == 1:
            snap = next(iter(unique.values()))
            log.warning("결과 불명 주문을 찾았습니다: %s → orderId %s…", order.client_order_id, snap.order_id[:12])
            t.order_id = snap.order_id
            self._by_order_id[snap.order_id] = t.client_order_id
            async with self._lock:
                await self._apply(t, snap)
            status: OrderStatus = t.status if t.status not in ("NEW", "UNKNOWN") else "PENDING"
            return OrderUpdate(t.client_order_id, status, snap.order_id)
        if len(unique) > 1:
            log.error("결과 불명 주문 후보가 %d건 → 사람이 확인해야 합니다: %s", len(unique), order.client_order_id)
            return OrderUpdate(order.client_order_id, "UNKNOWN")
        if self._clock() - order.created_at > IDEMPOTENCY_WINDOW:
            t.closed = True
            return None  # 멱등 기간이 지나도록 없음 → 들어가지 않은 주문
        return OrderUpdate(order.client_order_id, "UNKNOWN")
