"""거래 비용 모델 (수수료, 매도세, 슬리피지).

기본값은 대략적인 추정치다. 실제 수수료는 `stockbot check` 의 수수료 조회 결과로 확인하고
config/settings.yaml 의 backtest.costs 에서 바꿀 것.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from stockbot.domain import Side

BPS = Decimal(10000)


@dataclass(frozen=True)
class CostModel:
    commission_rate: Decimal = Decimal("0.00015")  # 매수·매도 각각, 체결금액 대비
    sell_tax_rate: Decimal = Decimal("0")  # 매도 시에만 (국내 증권거래세 등)
    slippage_bps: Decimal = Decimal("5")  # 체결가가 기준가보다 불리하게 밀리는 정도 (1bp = 0.01%)

    def __post_init__(self) -> None:
        for name in ("commission_rate", "sell_tax_rate", "slippage_bps"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} 는 0 이상이어야 합니다")

    def fill_price(self, side: Side, reference: Decimal) -> Decimal:
        """기준가(시가 등)에 슬리피지를 반영한 체결가."""
        adj = reference * self.slippage_bps / BPS
        return reference + adj if side == "BUY" else reference - adj

    def commission(self, notional: Decimal) -> Decimal:
        return notional * self.commission_rate

    def tax(self, side: Side, notional: Decimal) -> Decimal:
        return notional * self.sell_tax_rate if side == "SELL" else Decimal(0)

    def buy_cost_per_share(self, reference: Decimal) -> Decimal:
        """매수 1주에 드는 총 현금 (슬리피지 + 수수료)."""
        price = self.fill_price("BUY", reference)
        return price * (1 + self.commission_rate)
