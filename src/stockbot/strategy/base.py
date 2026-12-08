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
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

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


IntradayPhase = Literal["normal", "no_entry", "flatten"]


class IntradaySpec(BaseModel):
    """당일 청산 (단타). 전략 YAML 의 `intraday:` 로 켜고 끈다. 기본은 꺼짐.

    - flatten: 켜면 정규장 마감 flatten_minutes 분 전부터 보유 전량 매도, 미체결 매수 취소.
    - entry_cutoff_minutes: 마감 이 분 전부터 신규 매수 금지 (청산 구간도 당연히 금지).
    - 켜져 있으면 백테스트도 정규장 안에서만 매수하고 같은 시각에 청산한다.
    국내 정규장 마감 15:20~15:30 은 동시호가라, 연속 매매 시간에 팔리도록 flatten_minutes 는 10분보다 크게 둔다.
    """

    model_config = ConfigDict(extra="forbid")

    flatten: bool = False
    flatten_minutes: int = Field(20, ge=1, le=120)
    entry_cutoff_minutes: int = Field(30, ge=0, le=240)

    def phase(self, now: datetime, close: datetime | None) -> IntradayPhase:
        """정규장 마감 시각 기준 지금 단계. 꺼져 있거나 마감 시각을 모르면 normal."""
        if not self.flatten or close is None:
            return "normal"
        left = close - now
        if left <= timedelta(minutes=self.flatten_minutes):
            return "flatten"
        if left <= timedelta(minutes=self.entry_cutoff_minutes):
            return "no_entry"
        return "normal"


class Strategy(ABC):
    """모든 전략의 베이스.

    하위 클래스는 `key` 와 `Params`(pydantic 모델)를 정의하고 `on_bar` 를 구현한다.
    """

    key: ClassVar[str] = ""
    Params: ClassVar[type[BaseModel]] = NoParams
    intraday: IntradaySpec = IntradaySpec()  # 전략 YAML 의 intraday: 로 바뀐다 (build_strategy)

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
