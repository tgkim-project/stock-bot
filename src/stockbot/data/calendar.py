"""국내 장 운영 정보 (KRX + NXT 통합).

- 휴장일: 해당 날짜의 integrated 가 null.
- 세션: 프리마켓 / 정규장 / 애프터마켓. 시간은 토스가 날짜별로 내려주는 값을 그대로 쓴다
  (수능일 지연 개장 등 특수일도 자동 반영).
- 같은 날짜는 한 번만 조회하고 캐시한다 (MARKET_INFO 한도 3/s).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from typing import Literal

from stockbot.clock import KST, ensure_aware, now_kst
from stockbot.toss.models import KrCalendarDay, MarketSession
from stockbot.toss.rest import TossRestClient

Phase = Literal["closed", "pre", "regular", "after"]

MAX_LOOKAHEAD_DAYS = 31


def phase_at(day: KrCalendarDay, now: datetime) -> Phase:
    sessions = day.integrated
    if sessions is None:
        return "closed"
    candidates: list[tuple[Phase, MarketSession | None]] = [
        ("pre", sessions.pre_market),
        ("regular", sessions.regular_market),
        ("after", sessions.after_market),
    ]
    for name, sess in candidates:
        if sess is not None and sess.start_time <= now < sess.end_time:
            return name
    return "closed"


class MarketCalendar:
    def __init__(self, rest: TossRestClient, *, clock: Callable[[], datetime] = now_kst) -> None:
        self._rest = rest
        self._clock = clock
        self._days: dict[date, KrCalendarDay] = {}
        self._next: dict[date, date] = {}

    def _today(self, now: datetime | None) -> tuple[datetime, date]:
        now = ensure_aware(now) if now is not None else self._clock()
        return now, now.astimezone(KST).date()

    async def _fetch(self, on: date) -> None:
        cal = await self._rest.market_calendar_kr(on)
        self._days[on] = cal.today
        for d in (cal.previous_business_day, cal.next_business_day):
            self._days.setdefault(d.date, d)
        self._next[on] = cal.next_business_day.date

    async def day(self, on: date | None = None) -> KrCalendarDay:
        if on is None:
            _, on = self._today(None)
        if on not in self._days:
            await self._fetch(on)
        return self._days[on]

    async def phase(self, now: datetime | None = None) -> Phase:
        now, today = self._today(now)
        return phase_at(await self.day(today), now)

    async def next_regular_open(self, now: datetime | None = None) -> datetime:
        """지금 이후 가장 가까운 정규장 시작 시각."""
        now, d = self._today(now)
        for _ in range(MAX_LOOKAHEAD_DAYS):
            day = await self.day(d)
            reg = day.integrated.regular_market if day.integrated else None
            if reg is not None and reg.start_time > now:
                return reg.start_time
            if d not in self._next:
                await self._fetch(d)
            nxt = self._next[d]
            if nxt <= d:
                break
            d = nxt
        raise RuntimeError(f"{MAX_LOOKAHEAD_DAYS}일 안에 정규장 개장일을 찾지 못했습니다")
