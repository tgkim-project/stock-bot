"""예제 전략: 이동평균 교차 (골든/데드 크로스).

- 단기 이평이 장기 이평을 아래→위로 뚫으면 목표 비중 `weight` 로 매수
- 위→아래로 뚫으면 전량 매도
- 교차가 일어난 봉에서만 신호를 낸다 (매 봉마다 같은 신호를 반복하지 않음)

학습·검증용 예제이며 수익을 기대하는 전략이 아니다.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from stockbot.data.bars import Bar
from stockbot.domain import Signal
from stockbot.strategy.base import Strategy, StrategyContext


class SmaCrossParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fast: int = Field(5, ge=1, le=500)
    slow: int = Field(20, ge=2, le=1000)
    weight: Decimal = Field(Decimal("0.1"), gt=0, le=1)  # 종목당 평가자산 대비 비중

    @model_validator(mode="after")
    def _fast_lt_slow(self) -> SmaCrossParams:
        if self.fast >= self.slow:
            raise ValueError(f"fast({self.fast}) 는 slow({self.slow}) 보다 작아야 합니다")
        return self


def _mean(values: list[Decimal]) -> Decimal:
    return sum(values, Decimal(0)) / len(values)


class SmaCross(Strategy):
    key = "sma_cross"
    Params = SmaCrossParams
    params: SmaCrossParams

    @property
    def warmup(self) -> int:
        return self.params.slow + 1

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        p = self.params
        hist = ctx.history(bar.symbol, p.slow + 1)
        if len(hist) < p.slow + 1:
            return []
        closes = [b.close for b in hist]
        fast_now, slow_now = _mean(closes[-p.fast :]), _mean(closes[-p.slow :])
        fast_prev, slow_prev = _mean(closes[-p.fast - 1 : -1]), _mean(closes[-p.slow - 1 : -1])

        holding = ctx.position(bar.symbol).quantity > 0
        if fast_prev <= slow_prev and fast_now > slow_now and not holding:
            return [Signal(bar.symbol, target_weight=p.weight, reason=f"골든크로스 SMA{p.fast}>{p.slow}")]
        if fast_prev >= slow_prev and fast_now < slow_now and holding:
            return [Signal(bar.symbol, target_weight=Decimal(0), reason=f"데드크로스 SMA{p.fast}<{p.slow}")]
        return []
