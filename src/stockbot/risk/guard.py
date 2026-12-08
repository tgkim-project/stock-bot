"""장 운영 시간과 종목 상태(거래정지·투자경고) 확인.

- 국내: 토스 장 운영 정보(MarketCalendar)의 정규장만 허용 (시간외 거래 안 함 — DESIGN 12장 기본 가정).
- 미국: 뉴욕 시간 평일 09:30~16:00 (미국 휴장일은 모름).
- 종목 상태는 하루 한 번 조회해서 캐시. 조회에 실패한 종목은 '확인 실패'로 주문을 막는다 (불확실하면 멈춤).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime

from stockbot.clock import KST, now_utc
from stockbot.data.calendar import MarketCalendar
from stockbot.market import market_date, market_of, regular_hours, us_regular_open
from stockbot.toss.errors import TossError
from stockbot.toss.rest import TossRestClient

log = logging.getLogger(__name__)


class SessionHours:
    def __init__(self, calendar: MarketCalendar | None) -> None:
        self._calendar = calendar

    async def is_open(self, symbol: str, now: datetime) -> bool:
        if market_of(symbol) == "us":
            return us_regular_open(now)
        if self._calendar is None:
            return False
        try:
            return await self._calendar.phase(now) == "regular"
        except TossError as e:
            log.warning("장 운영 정보 조회 실패 → 장 닫힘으로 간주: %s", e)
            return False

    async def regular_close(self, symbol: str, now: datetime) -> datetime | None:
        """오늘(시장 현지 날짜) 정규장 마감 시각. 휴장이면 None. 국내는 캘린더 값(조기 마감 등 반영)."""
        day = market_date(symbol, now)
        if market_of(symbol) == "us":
            return regular_hours(symbol, day)[1] if day.weekday() < 5 else None
        if self._calendar is None:
            return regular_hours(symbol, day)[1]
        try:
            cal = await self._calendar.day(day)
        except TossError as e:
            log.warning("장 운영 정보 조회 실패 → 기본 마감 15:30 으로 간주: %s", e)
            return regular_hours(symbol, day)[1]
        reg = cal.integrated.regular_market if cal.integrated else None
        return reg.end_time if reg is not None else None


def _matches(warning_type: str, patterns: Iterable[str]) -> bool:
    for p in patterns:
        if p.endswith("*") and warning_type.startswith(p[:-1]):
            return True
        if warning_type == p:
            return True
    return False


class SymbolGuard:
    def __init__(
        self,
        rest: TossRestClient,
        block_warnings: Sequence[str],
        *,
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self._rest = rest
        self._patterns = list(block_warnings)
        self._clock = clock
        self._blocked: dict[str, str | None] = {}
        self._day: date | None = None

    def blocked_reason(self, symbol: str) -> str | None:
        if symbol not in self._blocked:
            return "종목 상태 미확인"
        return self._blocked[symbol]

    async def refresh(self, symbols: Sequence[str]) -> None:
        self._day = self._clock().astimezone(KST).date()
        status: dict[str, str | None] = {s: "종목 상태 확인 실패" for s in symbols}
        try:
            infos = {i.symbol: i for i in await self._rest.stocks(list(symbols))}
        except TossError as e:
            log.warning("종목 정보 조회 실패: %s", e)
            self._blocked = status
            return
        for sym in symbols:
            info = infos.get(sym)
            if info is None:
                status[sym] = "종목 정보 없음"
                continue
            if info.status != "ACTIVE":
                status[sym] = f"상장 상태 {info.status}"
                continue
            if info.trading_suspended:
                status[sym] = "거래정지"
                continue
            try:
                warnings = await self._rest.stock_warnings(sym)
            except TossError as e:
                log.warning("%s 투자경고 조회 실패: %s", sym, e)
                continue  # '확인 실패' 유지
            hits = sorted({w.warning_type for w in warnings if _matches(w.warning_type, self._patterns)})
            status[sym] = f"투자 경고: {', '.join(hits)}" if hits else None
        self._blocked = status
        for sym, reason in status.items():
            if reason:
                log.warning("주문 제한 종목 %s: %s", sym, reason)

    async def refresh_if_new_day(self, symbols: Sequence[str]) -> None:
        if self._day != self._clock().astimezone(KST).date():
            await self.refresh(symbols)
