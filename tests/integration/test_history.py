"""CandleSyncer — 토스 캔들 API 를 흉내 내는 가짜 API 로 검증."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from stockbot.clock import KST
from stockbot.data.history import CandleSyncer
from stockbot.storage import BarStore, connect
from stockbot.toss.errors import TossServerError
from stockbot.toss.models import Candle, CandlePage

DAY0 = datetime(2026, 11, 2, tzinfo=KST)  # 일봉 ts = 거래일 자정(KST)


def daily(i: int, close: Decimal) -> Candle:
    return Candle(
        timestamp=DAY0 + timedelta(days=i),
        open_price=close,
        high_price=close,
        low_price=close,
        close_price=close,
        volume=Decimal(1000),
        currency="KRW",
    )


class FakeCandleApi:
    """최신 → 과거 순으로 page_size 개씩 돌려준다. before 는 미포함(exclusive)."""

    def __init__(self, candles: list[Candle], page_size: int = 3) -> None:
        self.data = sorted(candles, key=lambda c: c.timestamp)
        self.page_size = page_size
        self.calls: list[datetime | None] = []
        self.fail_on_call: int | None = None
        self.stuck_cursor = False

    async def candles(self, symbol, interval, *, count=100, before=None, adjusted=True) -> CandlePage:
        self.calls.append(before)
        if self.fail_on_call == len(self.calls):
            raise TossServerError("일시 장애", status=500)
        pool = [c for c in self.data if before is None or c.timestamp < before]
        page = list(reversed(pool))[: self.page_size]
        if self.stuck_cursor:
            return CandlePage(candles=page, next_before=before or page[-1].timestamp)
        more = len(pool) > self.page_size
        return CandlePage(candles=page, next_before=page[-1].timestamp if page and more else None)


def series(n: int, scale: Decimal = Decimal(1)) -> list[Candle]:
    return [daily(i, (Decimal(100) + i) * scale) for i in range(n)]


@pytest.fixture
def store():
    conn = connect(":memory:")
    yield BarStore(conn)
    conn.close()


def clock_at(day_index: int, hour: int = 12):
    return lambda: DAY0 + timedelta(days=day_index, hours=hour)


async def test_full_sync_skips_in_progress_bar_and_respects_since(store):
    api = FakeCandleApi(series(11))  # day0..day10, 오늘 = day10 (진행 중)
    syncer = CandleSyncer(api, store, clock=clock_at(10))
    report = await syncer.sync("005930", "1d", DAY0 + timedelta(days=2))

    assert report.total == 8  # day2..day9
    assert report.newest == DAY0 + timedelta(days=9)  # 오늘(day10) 봉은 저장 안 함
    assert report.oldest == DAY0 + timedelta(days=2)
    assert store.complete_since("005930", "1d") == DAY0 + timedelta(days=2)
    assert not report.reset


async def test_incremental_sync_fetches_only_recent_pages(store):
    api = FakeCandleApi(series(11))
    await CandleSyncer(api, store, clock=clock_at(10)).sync("005930", "1d", DAY0)
    first_calls = len(api.calls)

    api.data.extend(series(14)[11:])  # day11..13 추가, 이틀 뒤
    api.data.sort(key=lambda c: c.timestamp)
    api.calls.clear()
    report = await CandleSyncer(api, store, clock=clock_at(13), overlap={"1d": 2}).sync("005930", "1d", DAY0)

    assert report.newest == DAY0 + timedelta(days=12)
    assert report.total == 13
    assert len(api.calls) == 2 < first_calls  # 처음부터 다시 받지 않는다
    assert not report.reset


async def test_adjusted_price_change_triggers_full_resync(store):
    api = FakeCandleApi(series(11))
    await CandleSyncer(api, store, clock=clock_at(10)).sync("005930", "1d", DAY0)

    api.data = series(11, scale=Decimal("0.5"))  # 1:2 액면분할 → 과거 가격 전부 절반
    report = await CandleSyncer(api, store, clock=clock_at(10)).sync("005930", "1d", DAY0)

    assert report.reset
    closes = [b.close for b in store.load("005930", "1d")]
    assert closes == [(Decimal(100) + i) * Decimal("0.5") for i in range(10)]


async def test_interrupted_full_sync_is_backfilled_next_time(store):
    api = FakeCandleApi(series(11))
    api.fail_on_call = 2
    with pytest.raises(TossServerError):
        await CandleSyncer(api, store, clock=clock_at(10)).sync("005930", "1d", DAY0)
    assert store.count("005930", "1d") == 2  # 첫 페이지만 저장 (오늘 봉 제외)
    assert store.complete_since("005930", "1d") is None

    api.fail_on_call = None
    report = await CandleSyncer(api, store, clock=clock_at(10)).sync("005930", "1d", DAY0)
    assert report.total == 10
    assert report.oldest == DAY0
    assert store.complete_since("005930", "1d") == DAY0


async def test_minute_bars_in_progress_are_skipped(store):
    t = datetime(2026, 12, 7, 9, 0, tzinfo=KST)
    candles = [
        Candle(timestamp=t + timedelta(minutes=i), open_price=1, high_price=1, low_price=1,
               close_price=1, volume=1, currency="KRW")
        for i in range(1, 6)  # 09:01 ~ 09:05
    ]
    api = FakeCandleApi(candles, page_size=10)
    now = t + timedelta(minutes=3, seconds=30)  # 09:03:30 → 09:04, 09:05 봉은 진행 중
    report = await CandleSyncer(api, store, clock=lambda: now).sync("005930", "1m", t)
    assert report.total == 3
    assert report.newest == t + timedelta(minutes=3)


async def test_stuck_cursor_does_not_loop_forever(store):
    api = FakeCandleApi(series(11))
    api.stuck_cursor = True
    await CandleSyncer(api, store, clock=clock_at(10)).sync("005930", "1d", DAY0)
    assert len(api.calls) <= 3


async def test_bad_interval(store):
    with pytest.raises(ValueError):
        await CandleSyncer(FakeCandleApi([]), store).sync("005930", "5m", DAY0)


async def test_no_data_symbol(store):
    report = await CandleSyncer(FakeCandleApi([]), store, clock=clock_at(10)).sync("005930", "1d", DAY0)
    assert report.total == 0 and report.newest is None
