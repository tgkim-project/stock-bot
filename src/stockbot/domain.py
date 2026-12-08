"""전략·리스크·OMS·브로커가 공통으로 쓰는 도메인 타입.

흐름: Strategy → Signal → (sizing) → OrderRequest → Risk → OMS → Broker → Fill → Portfolio
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

Side = Literal["BUY", "SELL"]
OrderType = Literal["LIMIT", "MARKET"]

ZERO = Decimal(0)


@dataclass(frozen=True)
class Signal:
    """전략이 내는 '목표'. 주문 수량 계산은 sizing 이 한다.

    - target_weight: 평가자산(equity) 대비 목표 비중 0 ~ 1 (0 = 전량 매도)
    - target_qty: 목표 보유 수량 (0 이상)
    둘 중 정확히 하나만 지정. 공매도(음수)는 지원하지 않는다.
    """

    symbol: str
    target_weight: Decimal | None = None
    target_qty: Decimal | None = None
    reason: str = ""
    order_type: OrderType = "MARKET"
    limit_price: Decimal | None = None

    def __post_init__(self) -> None:
        if (self.target_weight is None) == (self.target_qty is None):
            raise ValueError("target_weight 와 target_qty 중 정확히 하나만 지정해야 합니다")
        if self.target_weight is not None and not (ZERO <= self.target_weight <= 1):
            raise ValueError(f"target_weight 는 0 ~ 1 이어야 합니다: {self.target_weight}")
        if self.target_qty is not None and self.target_qty < 0:
            raise ValueError(f"target_qty 는 0 이상이어야 합니다 (공매도 미지원): {self.target_qty}")
        if self.order_type == "LIMIT" and (self.limit_price is None or self.limit_price <= 0):
            raise ValueError("LIMIT 주문에는 양수 limit_price 가 필요합니다")
        if self.order_type == "MARKET" and self.limit_price is not None:
            raise ValueError("MARKET 주문에는 limit_price 를 지정하지 않습니다")


@dataclass(frozen=True)
class OrderRequest:
    """브로커에 낼 주문 한 건 (sizing 결과)."""

    symbol: str
    side: Side
    quantity: Decimal
    order_type: OrderType = "MARKET"
    limit_price: Decimal | None = None
    reason: str = ""
    liquidation: bool = False  # 당일 청산 매도 (하루 주문 수 한도에서 제외)

    def __post_init__(self) -> None:
        if self.quantity <= 0:
            raise ValueError(f"주문 수량은 양수여야 합니다: {self.quantity}")
        if self.liquidation and self.side != "SELL":
            raise ValueError("청산 주문은 매도만 가능합니다")
        if self.order_type == "LIMIT" and (self.limit_price is None or self.limit_price <= 0):
            raise ValueError("LIMIT 주문에는 양수 limit_price 가 필요합니다")


@dataclass(frozen=True)
class Fill:
    """체결 한 건. price 는 슬리피지가 반영된 실제 체결가."""

    symbol: str
    side: Side
    quantity: Decimal
    price: Decimal
    ts: datetime
    commission: Decimal = ZERO
    tax: Decimal = ZERO
    order_id: str = ""

    @property
    def gross(self) -> Decimal:
        return self.quantity * self.price

    @property
    def fees(self) -> Decimal:
        return self.commission + self.tax


@dataclass
class Position:
    symbol: str
    quantity: Decimal = ZERO
    avg_price: Decimal = ZERO  # 매수 수수료 미포함 평균 단가
    cost_fees: Decimal = ZERO  # 보유분에 남아 있는 매수 수수료 (실현손익 계산용)

    @property
    def is_flat(self) -> bool:
        return self.quantity == 0
