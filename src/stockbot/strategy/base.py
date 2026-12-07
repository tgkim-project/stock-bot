"""전략 인터페이스.

전략은 주문을 직접 내지 않는다. 봉이 완성될 때마다 `on_bar` 에서 Signal(목표 비중/수량)을 돌려줄 뿐이다.
같은 전략 코드가 백테스트 / 페이퍼 / 실거래에서 그대로 돈다.

규칙:
- `ctx.history(symbol, n)` 은 지금 막 완성된 봉까지만 준다 (미래 데이터 없음).
- 신호는 다음 봉 시가(백테스트) 또는 즉시(실시간) 주문으로 이어진다.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError

from stockbot.data.bars import Bar, Timeframe
from stockbot.domain import Fill, Position, Signal


class StrategyError(ValueError):
    """전략 설정/파라미터 오류."""


class StrategyContext(Protocol):
    """전략이 볼 수 있는 계좌·시세 상태 (읽기 전용)."""

    @property
    def now(self) -> datetime: ...

    @property
    def cash(self) -> Decimal: ...

    @property
    def equity(self) -> Decimal: ...

    def position(self, symbol: str) -> Position: ...

    def history(self, symbol: str, n: int) -> Sequence[Bar]:
        """최근 n 개 완성 봉 (오래된 것 → 최신, 마지막이 방금 완성된 봉)."""
        ...

    def last_price(self, symbol: str) -> Decimal | None: ...


class NoParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Strategy(ABC):
    """모든 전략의 베이스.

    하위 클래스는 `key` 와 `Params`(pydantic 모델)를 정의하고 `on_bar` 를 구현한다.
    """

    key: ClassVar[str] = ""
    Params: ClassVar[type[BaseModel]] = NoParams

    def __init__(
        self,
        name: str,
        symbols: Sequence[str],
        timeframe: Timeframe,
        params: Mapping[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.symbols = list(symbols)
        self.timeframe = timeframe
        try:
            self.params = self.Params.model_validate(dict(params or {}))
        except ValidationError as e:
            raise StrategyError(f"전략 {name!r} 파라미터 오류:\n{e}") from e

    @property
    def warmup(self) -> int:
        """첫 신호 전에 필요한 봉 개수. 백테스트는 시작일 이전 데이터로 이만큼 미리 채운다."""
        return 0

    def on_start(self, ctx: StrategyContext) -> None:  # noqa: B027 - 선택 구현
        """첫 봉 전에 한 번."""

    @abstractmethod
    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]:
        """봉 하나가 완성될 때마다 (종목별로) 호출."""

    def on_fill(self, fill: Fill, ctx: StrategyContext) -> None:  # noqa: B027 - 선택 구현
        """내 주문이 체결됐을 때."""

    def __repr__(self) -> str:
        return f"{type(self).__name__}(name={self.name!r}, symbols={self.symbols}, timeframe={self.timeframe})"
