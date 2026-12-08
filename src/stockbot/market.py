"""시장 구분과 미국 정규장 시간.

- 종목 코드가 숫자로 시작하면 국내(KR), 아니면 미국(US). (국내: 005930, 0101N0 / 미국: AAPL, BRK.B)
- 국내 장 운영 시간은 토스 market-calendar API(MarketCalendar)를 쓴다.
- 미국은 캘린더 API 가 없어 뉴욕 시간 평일 09:30~16:00 으로만 판단한다 (미국 휴장일은 모름 → 시세가 없으면 주문 안 함).
"""

from __future__ import annotations

from datetime import date, datetime, time, tzinfo
from typing import Literal
from zoneinfo import ZoneInfo

from stockbot.clock import KST

Market = Literal["kr", "us"]

NEW_YORK = ZoneInfo("America/New_York")
US_OPEN = time(9, 30)
US_CLOSE = time(16, 0)
KR_OPEN = time(9, 0)  # 국내 정규장 기본 시간 (실시간은 캘린더 API 값 우선, 백테스트는 이것)
KR_CLOSE = time(15, 30)


def market_of(symbol: str) -> Market:
    if not symbol:
        raise ValueError("빈 종목 코드")
    return "kr" if symbol[0].isdigit() else "us"


def currency_of(symbol: str) -> str:
    return "KRW" if market_of(symbol) == "kr" else "USD"


def market_tz(symbol: str) -> tzinfo:
    return KST if market_of(symbol) == "kr" else NEW_YORK


def market_date(symbol: str, now: datetime) -> date:
    """그 시장의 현지 날짜 (미국 종목은 뉴욕 날짜). 일일 손실·주문 수·일일 리포트의 '하루' 기준."""
    return now.astimezone(market_tz(symbol)).date()


def bar_is_final(symbol: str, interval: str, ts: datetime, now: datetime) -> bool:
    """봉이 확정됐는가 (진행 중인 봉은 저장·전략 입력에서 제외).

    - 1분봉: ts(종료 시각)가 지났으면 확정.
    - 일봉: 그 시장 현지 날짜가 오늘보다 이전이면 확정. 미국 일봉을 KST 날짜로 판단하면
      KST 자정~06:00(미국 장중)에 진행 중인 봉을 확정으로 오인한다.
    """
    if interval == "1m":
        return ts <= now
    tz = market_tz(symbol)
    return ts.astimezone(tz).date() < now.astimezone(tz).date()


def regular_hours(symbol: str, day: date) -> tuple[datetime, datetime]:
    """그 시장 현지 날짜의 기본 정규장 시작·마감 (특수일·휴장 미반영 — 백테스트·대체값용)."""
    tz = market_tz(symbol)
    if market_of(symbol) == "kr":
        return datetime.combine(day, KR_OPEN, tzinfo=tz), datetime.combine(day, KR_CLOSE, tzinfo=tz)
    return datetime.combine(day, US_OPEN, tzinfo=tz), datetime.combine(day, US_CLOSE, tzinfo=tz)


def us_regular_open(now: datetime) -> bool:
    if now.tzinfo is None:
        raise ValueError("timezone 이 있는 시각이 필요합니다")
    ny = now.astimezone(NEW_YORK)
    return ny.weekday() < 5 and US_OPEN <= ny.time() < US_CLOSE
