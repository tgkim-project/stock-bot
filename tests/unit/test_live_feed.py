"""LiveBarFeed — 가짜 캔들 API 와 시계로 완성 봉만 나오는지 확인."""

from datetime import datetime, timedelta
from decimal import Decimal

from stockbot.clock import KST
from stockbot.data.bars import parse_timeframe
from stockbot.data.live import LiveBarFeed
from stockbot.toss.models import Candle, CandlePage

T0 = datetime(2026, 12, 8, 0, 0, tzinfo=KST)  # 1분봉 ts = 봉 종료 시각


def minute(i: int, price=100, volume=10, currency="USD") -> Candle:
    return Candle(
        timestamp=T0 + timedelta(minutes=i), open_price=Decimal(price), high_price=Decimal(price) + 1,
        low_price=Decimal(price) - 1, close_price=Decimal(price), volume=Decimal(volume), currency=currency,
    )


class FakeApi:
    """now 시점까지 '나온' 봉만 준다. 진행 중인 봉(ts > now)도 토스처럼 하나 섞어 준다."""

    def __init__(self, clock, n_minutes=600, page=200):
        self.clock = clock
        self.all = [minute(i, price=100 + i) for i in range(1, n_minutes)]
        self.page = page
        self.calls = []

    async def candles(self, symbol, interval, *, count=100, before=None, adjusted=True):
        self.calls.append((symbol, interval, count, before))
        now = self.clock()
        visible = [c for c in self.all if c.timestamp <= now + timedelta(minutes=1)]  # +1: 진행 중 봉
        if before is not None:
            visible = [c for c in visible if c.timestamp < before]
        page = list(reversed(visible))[: min(count, self.page)]
        nxt = page[-1].timestamp if page and len(visible) > len(page) else None
        return CandlePage(candles=page, next_before=nxt)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


async def test_warmup_and_poll_5m_buckets():
    clock = Clock(T0 + timedelta(minutes=62, seconds=3))  # 01:02:03
    api = FakeApi(clock)
    feed = LiveBarFeed(api, ["AAPL"], parse_timeframe("5m"), clock=clock)
    warm = await feed.warmup(4)
    bars = warm["AAPL"]
    assert [b.ts.strftime("%H:%M") for b in bars] == ["00:45", "00:50", "00:55", "01:00"]
    assert bars[-1].open == Decimal(156) and bars[-1].close == Decimal(160)  # 00:56~01:00

    clock.t = T0 + timedelta(minutes=64, seconds=3)
    assert await feed.poll() == []  # 01:05 버킷 진행 중
    clock.t = T0 + timedelta(minutes=65, seconds=3)
    new = await feed.poll()
    assert [b.ts.strftime("%H:%M") for b in new] == ["01:05"]
    assert new[0].open == Decimal(161) and new[0].close == Decimal(165)
    assert await feed.poll() == []  # 같은 봉을 두 번 내지 않는다


async def test_bucket_completes_after_late_tolerance_when_last_minute_missing():
    clock = Clock(T0 + timedelta(minutes=10, seconds=3))
    api = FakeApi(clock)
    api.all = [c for c in api.all if c.timestamp != T0 + timedelta(minutes=15)]  # 00:15 봉 누락
    feed = LiveBarFeed(api, ["AAPL"], parse_timeframe("5m"), clock=clock)
    await feed.warmup(1)
    clock.t = T0 + timedelta(minutes=15, seconds=3)
    assert await feed.poll() == []  # 마지막 1분봉이 아직 없다
    clock.t = T0 + timedelta(minutes=16, seconds=3)
    [b] = await feed.poll()
    assert b.ts == T0 + timedelta(minutes=15) and b.close == Decimal(114)


async def test_one_minute_bars_and_multiple_symbols_sorted():
    clock = Clock(T0 + timedelta(minutes=3, seconds=3))
    feed = LiveBarFeed(FakeApi(clock), ["MSFT", "AAPL"], parse_timeframe("1m"), clock=clock)
    warm = await feed.warmup(2)
    assert [b.ts.minute for b in warm["AAPL"]] == [2, 3]
    clock.t = T0 + timedelta(minutes=5, seconds=3)
    new = await feed.poll()
    assert [(b.ts.minute, b.symbol) for b in new] == [(4, "AAPL"), (4, "MSFT"), (5, "AAPL"), (5, "MSFT")]


async def test_warmup_paginates():
    clock = Clock(T0 + timedelta(minutes=500, seconds=3))
    api = FakeApi(clock, page=100)
    feed = LiveBarFeed(api, ["AAPL"], parse_timeframe("10m"), clock=clock)
    warm = await feed.warmup(30)  # 1분봉 310개 필요 → 100개씩 4페이지
    assert len(warm["AAPL"]) == 30
    assert len(api.calls) == 4


async def test_daily_feed_uses_market_local_date():
    us_day = datetime(2026, 12, 7, 14, 0, tzinfo=KST)  # 뉴욕 12-07 자정

    class DailyApi:
        async def candles(self, symbol, interval, *, count=100, before=None, adjusted=True):
            assert interval == "1d"
            cs = [Candle(timestamp=us_day - timedelta(days=d), open_price=1, high_price=1, low_price=1,
                         close_price=1, volume=1, currency="USD") for d in range(3)]
            return CandlePage(candles=cs, next_before=None)

    clock = Clock(datetime(2026, 12, 8, 1, 0, tzinfo=KST))  # 뉴욕 12-07 장중
    feed = LiveBarFeed(DailyApi(), ["AAPL"], parse_timeframe("1d"), clock=clock)
    warm = await feed.warmup(5)
    assert warm["AAPL"][-1].ts == us_day - timedelta(days=1)  # 진행 중인 12-07 봉 제외
    clock.t = datetime(2026, 12, 8, 14, 30, tzinfo=KST)  # 뉴욕 12-08 00:30
    [b] = await feed.poll()
    assert b.ts == us_day
    assert feed.seconds_until_next_poll() == 300.0


def test_seconds_until_next_poll_minute():
    clock = Clock(T0 + timedelta(seconds=50))
    feed = LiveBarFeed(None, ["AAPL"], parse_timeframe("1m"), clock=clock)
    assert feed.seconds_until_next_poll() == 13.0
