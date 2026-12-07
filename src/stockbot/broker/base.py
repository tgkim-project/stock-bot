"""브로커 인터페이스. 페이퍼(가상 체결)와 실거래(M6, 토스 주문 API)가 같은 모양을 따른다.

브로커가 '진실'이다: OMS 는 브로커가 알려주는 주문 상태·체결로 자기 기록을 맞춘다.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from stockbot.domain import Fill
from stockbot.oms.state import ManagedOrder, OrderStatus


class BrokerRejected(Exception):
    """브로커가 주문을 확실히 거부했다 (재시도해도 같은 결과)."""


class BrokerUnavailable(Exception):
    """전송 결과를 알 수 없다 (네트워크 오류 등) → 주문 상태 UNKNOWN."""


@dataclass(frozen=True)
class OrderUpdate:
    client_order_id: str
    status: OrderStatus
    broker_order_id: str | None = None
    fill: Fill | None = None  # 이 이벤트로 새로 생긴 체결
    message: str = ""


UpdateListener = Callable[[OrderUpdate], Awaitable[None]]


class Broker(Protocol):
    name: str

    def set_listener(self, listener: UpdateListener) -> None: ...

    async def submit(self, order: ManagedOrder) -> str:
        """주문 전송. 브로커 주문 ID 를 돌려준다. BrokerRejected / BrokerUnavailable."""
        ...

    async def cancel(self, order: ManagedOrder) -> None: ...

    async def fetch_order(self, order: ManagedOrder) -> OrderUpdate | None:
        """브로커가 아는 현재 상태 (모르는 주문이면 None)."""
        ...

    async def positions(self) -> dict[str, Decimal]: ...

    async def cash(self) -> Decimal: ...
