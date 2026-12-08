"""모델 학습용 시장 데이터 수집 (M7) — 가짜 토스 서버(respx)만 쓴다."""

from datetime import date, datetime, timedelta

import httpx
import pytest

from stockbot.cli_market import run_sync_market
from stockbot.clock import KST
from stockbot.data.market_sync import DailySeriesSyncer, IndexCandleSyncer
from stockbot.storage import BarStore
from stockbot.storage.market import MarketStore, connect_market

from tests.conftest import FakeTime

NOW = datetime(2026, 12, 8, 16, 0, tzinfo=KST)  # 장 마감 뒤


def idx_candle(start: datetime, price="2500"):
    return {"timestamp": start.isoformat(), "openPrice": price, "highPrice": price, "lowPrice": price,
            "closePrice": price, "volume": "1000"}


def index_route(day=date(2026, 12, 8)):
    """09:00~15:29 시작 1분봉 390개 (최신순, 200개씩)."""
    start = datetime.combine(day, datetime.min.time(), tzinfo=KST).replace(hour=9)
    all_ = [start + timedelta(minutes=i) for i in range(390)][::-1]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["interval"] == "1d":
            d0 = datetime.combine(day, datetime.min.time(), tzinfo=KST)
            days = [d0 - timedelta(days=i) for i in range(3)]
            return httpx.Response(200, json={"result": {"candles": [idx_candle(d) for d in days], "nextBefore": None}})
        before = request.url.params.get("before")
        rows = [t for t in all_ if before is None or t <= datetime.fromisoformat(before)]
        page = rows[:200]
        nxt = rows[200].isoformat() if len(rows) > 200 else None
        return httpx.Response(200, json={"result": {"candles": [idx_candle(t) for t in page], "nextBefore": nxt}})

    return handler


def daily_records(newest: date, n: int, **fields):
    return [{"date": (newest - timedelta(days=i)).isoformat(), "updatedAt": f"{newest}T18:00:00+09:00", **fields}
            for i in range(n)]


def series_route(newest=date(2026, 12, 8), total=150, page=100):
    recs = daily_records(newest, total, foreigner={"buyVolume": "10", "sellVolume": "4", "netBuyVolume": "6"})

    def handler(request: httpx.Request) -> httpx.Response:
        until = request.url.params.get("until")
        rows = [r for r in recs if until is None or r["date"] <= until]
        out = rows[: int(request.url.params.get("count", page))]
        nxt = rows[len(out)]["date"] if len(rows) > len(out) else None
        return httpx.Response(200, json={"result": {"records": out, "nextUntil": nxt}})

    return handler


def ranking_json(symbols):
    return {"result": {"rankedAt": "2026-12-08T15:40:00+09:00", "rankings": [
        {"rank": i + 1, "symbol": s, "currency": "KRW", "price": {"lastPrice": "1000", "basePrice": "990",
         "changeRate": "0.0101"}, "tradingVolume": "100", "tradingAmount": str(10_000 - i)}
        for i, s in enumerate(symbols)
    ]}}


async def test_index_minute_bars_shift_to_end_time(toss, api):
    api.get("/api/v1/market-indicators/KOSPI/candles").mock(side_effect=index_route())
    conn = connect_market(":memory:")
    store = BarStore(conn)
    r = await IndexCandleSyncer(toss.rest, store, clock=lambda: NOW).sync(
        "KOSPI", "1m", datetime(2026, 12, 8, tzinfo=KST)
    )
    assert r.total == 390 and r.requests == 2
    bars = store.load("KOSPI", "1m")
    # 문서상 시작 시각 09:00 → 종목 봉과 같은 종료 시각 09:01 로 저장
    assert bars[0].ts == datetime(2026, 12, 8, 9, 1, tzinfo=KST)
    assert bars[-1].ts == datetime(2026, 12, 8, 15, 30, tzinfo=KST)
    assert bars[0].currency == "KRW"


async def test_index_daily_skips_today(toss, api):
    api.get("/api/v1/market-indicators/KOSDAQ/candles").mock(side_effect=index_route())
    store = BarStore(connect_market(":memory:"))
    r = await IndexCandleSyncer(toss.rest, store, clock=lambda: NOW).sync(
        "KOSDAQ", "1d", datetime(2026, 12, 1, tzinfo=KST)
    )
    assert r.total == 2  # 오늘(12-08) 일봉은 진행 중으로 보고 저장 안 함


async def test_daily_series_full_then_incremental(toss, api):
    route = api.get("/api/v1/stocks/005930/investor-trading").mock(side_effect=series_route())
    store = MarketStore(connect_market(":memory:"))
    syncer = DailySeriesSyncer(toss.rest, store, clock=lambda: NOW)
    r = await syncer.sync("stock_investor", "005930", date(2026, 8, 1))
    assert r.requests == 2 and r.newest == date(2026, 12, 8) and r.oldest == date(2026, 8, 1)
    assert r.total == (date(2026, 12, 8) - date(2026, 8, 1)).days + 1
    [(d, rec)] = store.load_daily("stock_investor", "005930", since=date(2026, 12, 8))
    assert rec["foreigner"]["netBuyVolume"] == "6"

    # 두 번째: 마지막 날짜에서 7일 겹치는 첫 페이지만
    calls = route.call_count
    r2 = await syncer.sync("stock_investor", "005930", date(2026, 8, 1))
    assert route.call_count == calls + 1 and r2.total == r.total


async def test_toss_rest_validates_market_inputs(toss, api):
    with pytest.raises(ValueError):
        await toss.rest.index_candles("SPX", "1m")
    with pytest.raises(ValueError):
        await toss.rest.rankings("TOP_GAINERS", duration="realtime")
    with pytest.raises(ValueError):
        await toss.rest.market_investor_trading("KOSPI", interval="5m")


async def test_sync_market_cli(app_config, secrets, api):
    for sym in ("KOSPI", "KOSDAQ"):
        api.get(f"/api/v1/market-indicators/{sym}/candles").mock(side_effect=index_route())
        api.get(f"/api/v1/market-indicators/{sym}/investor-trading").mock(side_effect=series_route(total=20))
    rk = api.get("/api/v1/rankings").respond(json=ranking_json(["000660", "005930", "035420"]))
    api.get(url__regex=r"/api/v1/stocks/\d+/investor-trading").mock(side_effect=series_route(total=20))
    api.get(url__regex=r"/api/v1/stocks/\d+/program-trades").mock(side_effect=series_route(total=20))
    lines: list[str] = []
    code = await run_sync_market(
        app_config, secrets, symbols=["005930"], top=2, since=date(2026, 12, 1),
        out=lines.append, clock=lambda: NOW, sleep=FakeTime().sleep,
    )
    out = "\n".join(lines)
    assert code == 0, out
    assert "대상 종목 2개: 005930 000660" in out
    assert "[OK  ] 랭킹 MARKET_TRADING_AMOUNT - 3종목 (집계 12-08 15:40)" in out
    universe_call = next(c for c in rk.calls if c.request.url.params["type"] == "MARKET_TRADING_AMOUNT")
    assert universe_call.request.url.params["excludeInvestmentCaution"] == "true"

    m = MarketStore(connect_market(app_config.market_db_path))
    assert m.count_daily("market_investor", "KOSPI") == 8  # 12-01 ~ 12-08
    assert m.count_daily("program", "000660") == 8
    assert [r.symbol for r in m.latest_ranking("MARKET_TRADING_AMOUNT", "1d")][:2] == ["000660", "005930"]
    # 거래 DB 는 건드리지 않는다
    assert not app_config.db_path.exists()
    # 조회만: 주문 API 호출 없음
    assert all(c.request.method == "GET" or c.request.url.path == "/oauth2/token" for c in api.calls)


async def test_sync_market_rejects_us_symbols(app_config, secrets, api):
    lines: list[str] = []
    assert await run_sync_market(app_config, secrets, symbols=["AAPL"], out=lines.append) == 2
    assert not api.calls


async def test_sync_market_candles_go_to_market_db(app_config, secrets, api):
    for sym in ("KOSPI", "KOSDAQ"):
        api.get(f"/api/v1/market-indicators/{sym}/candles").mock(side_effect=index_route())
        api.get(f"/api/v1/market-indicators/{sym}/investor-trading").mock(side_effect=series_route(total=5))
    api.get("/api/v1/rankings").respond(json=ranking_json([]))
    api.get(url__regex=r"/api/v1/stocks/\d+/investor-trading").mock(side_effect=series_route(total=5))
    api.get(url__regex=r"/api/v1/stocks/\d+/program-trades").mock(side_effect=series_route(total=5))
    candle = {"timestamp": "2026-12-08T09:01:00+09:00", "openPrice": "100", "highPrice": "100", "lowPrice": "100",
              "closePrice": "100", "volume": "5", "currency": "KRW"}
    api.get("/api/v1/candles").respond(json={"result": {"candles": [candle], "nextBefore": None}})
    lines: list[str] = []
    code = await run_sync_market(
        app_config, secrets, symbols=["005930"], since=date(2026, 12, 1), candles=True,
        out=lines.append, clock=lambda: NOW, sleep=FakeTime().sleep,
    )
    assert code == 0, chr(10).join(lines)
    assert BarStore(connect_market(app_config.market_db_path)).count("005930", "1m") == 1
    assert not app_config.db_path.exists()
