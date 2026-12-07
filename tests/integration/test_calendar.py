from datetime import date, datetime, timedelta

import pytest

from stockbot.clock import KST
from stockbot.data.calendar import MarketCalendar, phase_at
from stockbot.toss.models import KrCalendarDay, KrMarketCalendar


def _t(d: date, hh: int, mm: int) -> str:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=KST).isoformat()


def make_day(d: date, open_: bool) -> dict:
    if not open_:
        return {"date": d.isoformat(), "integrated": None}
    return {
        "date": d.isoformat(),
        "integrated": {
            "preMarket": {"startTime": _t(d, 8, 0), "endTime": _t(d, 9, 0)},
            "regularMarket": {"startTime": _t(d, 9, 0), "endTime": _t(d, 15, 30)},
            "afterMarket": {"startTime": _t(d, 15, 30), "endTime": _t(d, 20, 0)},
        },
    }


class FakeCalendarApi:
    """주말과 holidays 는 휴장인 가짜 장 운영 정보 API."""

    def __init__(self, holidays: set[date] = frozenset()) -> None:
        self.holidays = holidays
        self.calls: list[date] = []

    def is_open(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def _step(self, d: date, delta: int) -> date:
        d += timedelta(days=delta)
        while not self.is_open(d):
            d += timedelta(days=delta)
        return d

    async def market_calendar_kr(self, on: date | None = None) -> KrMarketCalendar:
        self.calls.append(on)
        return KrMarketCalendar.model_validate(
            {
                "today": make_day(on, self.is_open(on)),
                "previousBusinessDay": make_day(self._step(on, -1), True),
                "nextBusinessDay": make_day(self._step(on, 1), True),
            }
        )


FRI = date(2026, 12, 4)
MON = date(2026, 12, 7)


def kst(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=KST)


@pytest.mark.parametrize(
    ("hh", "mm", "phase"),
    [(7, 59, "closed"), (8, 30, "pre"), (9, 0, "regular"), (15, 29, "regular"), (15, 30, "after"), (20, 0, "closed")],
)
def test_phase_at(hh, mm, phase):
    day = KrCalendarDay.model_validate(make_day(MON, True))
    assert phase_at(day, kst(MON, hh, mm)) == phase


def test_phase_at_holiday():
    day = KrCalendarDay.model_validate(make_day(MON, False))
    assert phase_at(day, kst(MON, 10)) == "closed"


async def test_day_is_cached():
    api = FakeCalendarApi()
    cal = MarketCalendar(api, clock=lambda: kst(MON, 10))
    assert (await cal.day()).is_open
    await cal.day()
    await cal.phase()
    assert api.calls == [MON]


async def test_next_open_before_open_is_today():
    cal = MarketCalendar(FakeCalendarApi(), clock=lambda: kst(MON, 8, 30))
    assert await cal.next_regular_open() == kst(MON, 9)


async def test_next_open_skips_weekend():
    cal = MarketCalendar(FakeCalendarApi())
    assert await cal.next_regular_open(kst(FRI, 10)) == kst(MON, 9)


async def test_next_open_skips_holiday():
    api = FakeCalendarApi(holidays={MON})
    cal = MarketCalendar(api)
    assert await cal.next_regular_open(kst(FRI, 16)) == kst(MON + timedelta(days=1), 9)
    assert await cal.phase(kst(MON, 10)) == "closed"
