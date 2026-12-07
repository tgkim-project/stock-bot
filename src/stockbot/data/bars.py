"""봉(Bar) 모델과 리샘플링.

시각 규칙 (토스 캔들과 동일):
- 분봉의 ts 는 **봉 종료 시각**. 09:01 봉 = 09:00:00 ~ 09:00:59.999 체결.
- N분봉도 종료 시각 기준. 5분봉 09:05 = 1분봉 09:01 ~ 09:05.
- 일봉의 ts 는 거래일 현지 자정(KST 로 표기).

토스는 1m / 1d 만 주므로 다른 분 단위는 1분봉을 리샘플링해서 만든다.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from stockbot.toss.models import Candle

# 60 의 약수만 허용 → 버킷이 항상 정시(KST)에 맞춰진다 (KST 오프셋 540분도 이 값들로 나눠떨어짐)
ALLOWED_MINUTES = (1, 2, 3, 5, 10, 15, 20, 30, 60)


@dataclass(frozen=True, slots=True)
class Bar:
    symbol: str
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    currency: str

    @classmethod
    def from_candle(cls, symbol: str, c: Candle) -> Bar:
        return cls(
            symbol=symbol,
            ts=c.timestamp,
            open=c.open_price,
            high=c.high_price,
            low=c.low_price,
            close=c.close_price,
            volume=c.volume,
            currency=c.currency,
        )


@dataclass(frozen=True)
class Timeframe:
    minutes: int | None  # None = 일봉

    @property
    def is_daily(self) -> bool:
        return self.minutes is None

    @property
    def base_interval(self) -> str:
        """DB 에서 읽어야 할 원본 주기."""
        return "1d" if self.is_daily else "1m"

    def __str__(self) -> str:
        return "1d" if self.is_daily else f"{self.minutes}m"


_TF_RE = re.compile(r"^(\d+)m$")


def parse_timeframe(text: str) -> Timeframe:
    text = text.strip().lower()
    if text == "1d":
        return Timeframe(None)
    m = _TF_RE.match(text)
    if m and int(m.group(1)) in ALLOWED_MINUTES:
        return Timeframe(int(m.group(1)))
    allowed = ", ".join(f"{n}m" for n in ALLOWED_MINUTES)
    raise ValueError(f"지원하지 않는 주기: {text!r} (가능: {allowed}, 1d)")


def _bucket_end(ts: datetime, minutes: int) -> datetime:
    epoch_min = math.ceil(ts.timestamp() / 60)
    end_min = -(-epoch_min // minutes) * minutes  # 올림
    return datetime.fromtimestamp(end_min * 60, ts.tzinfo)


def resample(bars: Sequence[Bar], minutes: int) -> list[Bar]:
    """1분봉 → N분봉.

    - 입력은 한 종목의 1분봉. 순서는 상관없다.
    - 거래량 0 인 1분봉은 토스가 직전가로 채운 '빈 봉'이라 OHLC 계산에서 뺀다.
      (빼지 않으면 장 시작 버킷의 시가가 전일 종가로 잡힌다) 버킷 전체가 빈 봉이면 마지막 빈 봉 값을 쓴다.
    - 마지막 버킷은 아직 다 안 찼을 수 있다. 완성 여부 판단은 호출 측 몫.
    """
    if minutes not in ALLOWED_MINUTES:
        raise ValueError(f"지원하지 않는 분 단위: {minutes}")
    if not bars:
        return []
    symbols = {b.symbol for b in bars}
    if len(symbols) > 1:
        raise ValueError(f"한 종목만 리샘플링할 수 있습니다: {sorted(symbols)}")
    ordered = sorted(bars, key=lambda b: b.ts)
    if minutes == 1:
        return ordered

    groups: dict[datetime, list[Bar]] = {}
    for b in ordered:
        groups.setdefault(_bucket_end(b.ts, minutes), []).append(b)

    out: list[Bar] = []
    for end, group in groups.items():
        traded = [b for b in group if b.volume > 0]
        if traded:
            out.append(
                Bar(
                    symbol=group[0].symbol,
                    ts=end,
                    open=traded[0].open,
                    high=max(b.high for b in traded),
                    low=min(b.low for b in traded),
                    close=traded[-1].close,
                    volume=sum((b.volume for b in traded), Decimal(0)),
                    currency=group[0].currency,
                )
            )
        else:
            last = group[-1]
            out.append(
                Bar(last.symbol, end, last.close, last.close, last.close, last.close, Decimal(0), last.currency)
            )
    return out
