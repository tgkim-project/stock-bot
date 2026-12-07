"""OMS 주문 상태.

    NEW ──(브로커 전송)──▶ PENDING ──▶ PARTIAL_FILLED ──▶ FILLED
     │                        │               │
     │                        └──▶ CANCELED / REJECTED
     └──(전송 결과 모름: 네트워크 오류 등)──▶ UNKNOWN  → 킬스위치 + 재동기화 대상

토스 OrderStatus 의 PENDING_CANCEL / PENDING_REPLACE 는 PENDING 으로, REPLACED 는 별도 처리 없이 열린 주문으로 본다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Literal

from stockbot.domain import ZERO, OrderType, Side

OrderStatus = Literal["NEW", "PENDING", "PARTIAL_FILLED", "FILLED", "CANCELED", "REJECTED", "UNKNOWN"]

OPEN_STATUSES: frozenset[str] = frozenset({"NEW", "PENDING", "PARTIAL_FILLED", "UNKNOWN"})
TERMINAL_STATUSES: frozenset[str] = frozenset({"FILLED", "CANCELED", "REJECTED"})

# 토스 주문 상태 → OMS 상태
TOSS_STATUS_MAP: dict[str, OrderStatus] = {
    "PENDING": "PENDING",
    "PENDING_CANCEL": "PENDING",
    "PENDING_REPLACE": "PENDING",
    "PARTIAL_FILLED": "PARTIAL_FILLED",
    "FILLED": "FILLED",
    "CANCELED": "CANCELED",
    "REJECTED": "REJECTED",
    "REPLACED": "PENDING",
    "CANCEL_REJECTED": "PENDING",
    "REPLACE_REJECTED": "PENDING",
}


@dataclass
class ManagedOrder:
    client_order_id: str
    strategy: str
    broker: str
    symbol: str
    side: Side
    order_type: OrderType
    quantity: Decimal
    created_at: datetime
    updated_at: datetime
    limit_price: Decimal | None = None
    reason: str = ""
    status: OrderStatus = "NEW"
    broker_order_id: str | None = None
    filled_qty: Decimal = ZERO
    avg_fill_price: Decimal | None = None
    error: str | None = None
    extra: dict[str, object] = field(default_factory=dict, compare=False)

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @property
    def remaining(self) -> Decimal:
        return self.quantity - self.filled_qty

    def record_fill(self, qty: Decimal, price: Decimal) -> None:
        if qty <= 0 or qty > self.remaining:
            raise ValueError(f"체결 수량 오류: {qty} (남은 수량 {self.remaining}) {self.client_order_id}")
        total = self.filled_qty + qty
        prev = (self.avg_fill_price or ZERO) * self.filled_qty
        self.avg_fill_price = (prev + price * qty) / total
        self.filled_qty = total
        self.status = "FILLED" if self.filled_qty == self.quantity else "PARTIAL_FILLED"
