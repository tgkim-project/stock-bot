"""모델 학습용 시장 데이터 수집 (M7, 조회 API 만). → data/market.db

- 지수 봉 (KOSPI·KOSDAQ 1분봉·일봉): 종목 캔들 수집기(CandleSyncer)를 그대로 쓰고 응답만 바꿔 끼운다.
  지수 캔들 timestamp 는 '봉 시작 시각'이라 1분봉은 +1분 해서 종목 봉과 같은 '종료 시각'으로 맞춘다.
  (문서 기준. 실데이터로 첫 수집 때 09:01 봉이 첫 봉인지 확인할 것)
- 일별 시계열 (종목 투자자별·프로그램매매, 시장 투자자별): 최신부터 과거로 받아 덮어쓴다.
  이미 받은 구간이 있으면 마지막 날짜에서 overlap_days 만큼만 겹쳐 다시 받는다 (잠정치 → 확정치 갱신).
- 랭킹: 호출 시점 스냅숏을 쌓는다.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from stockbot.clock import KST, now_utc
from stockbot.data.history import CandleSyncer
from stockbot.storage.market import MarketStore
from stockbot.toss.models import Candle, CandlePage, DailySeriesPage
from stockbot.toss.rest import MAX_CANDLES, TossRestClient

log = logging.getLogger(__name__)

INDEX_MINUTE_SHIFT = timedelta(minutes=1)


class IndexCandleSyncer(CandleSyncer):
    """지수 봉 증분 수집. 저장소는 market.db 의 BarStore."""

    def _is_final(self, symbol: str, interval: str, ts: datetime, now: datetime) -> bool:
        if interval == "1m":
            return ts <= now
        return ts.astimezone(KST).date() < now.astimezone(KST).date()

    async def _page(self, symbol, interval, before, report) -> CandlePage:  # type: ignore[override]
        report.requests += 1
        page = await self._rest.index_candles(symbol, interval, count=MAX_CANDLES, before=before)
        shift = INDEX_MINUTE_SHIFT if interval == "1m" else timedelta(0)
        candles = [
            Candle(
                timestamp=c.timestamp + shift, open_price=c.open_price, high_price=c.high_price,
                low_price=c.low_price, close_price=c.close_price, volume=c.volume, currency="KRW",
            )
            for c in page.candles
        ]
        return CandlePage(candles=candles, next_before=page.next_before)


@dataclass
class DailyReport:
    kind: str
    key: str
    requests: int = 0
    upserted: int = 0
    total: int = 0
    oldest: date | None = None
    newest: date | None = None


Fetch = Callable[[date | None], Awaitable[DailySeriesPage]]


class DailySeriesSyncer:
    def __init__(
        self, rest: TossRestClient, store: MarketStore, *, clock: Callable[[], datetime] = now_utc, overlap_days: int = 7
    ) -> None:
        self._rest = rest
        self._store = store
        self._clock = clock
        self._overlap = timedelta(days=overlap_days)

    def _fetcher(self, kind: str, key: str) -> Fetch:
        if kind == "stock_investor":
            return lambda until: self._rest.stock_investor_trading(key, until=until)
        if kind == "program":
            return lambda until: self._rest.program_trades(key, until=until)
        if kind == "market_investor":
            return lambda until: self._rest.market_investor_trading(key, interval="1d", until=until)
        raise ValueError(f"알 수 없는 kind: {kind}")

    async def sync(self, kind: str, key: str, since: date) -> DailyReport:
        store = self._store
        report = DailyReport(kind, key)
        fetch = self._fetcher(kind, key)
        latest = store.latest_daily(kind, key)
        earliest = store.earliest_daily(kind, key)
        if latest is None or earliest is None or earliest > since:
            stop = since  # 처음이거나 과거가 비어 있음 → since 까지 다 받는다
        else:
            stop = max(since, latest - self._overlap)

        until: date | None = None
        now = self._clock()
        while True:
            report.requests += 1
            page = await fetch(until)
            records = [r for r in page.records if date.fromisoformat(str(r["date"])) >= since]
            report.upserted += store.upsert_daily(kind, key, records, now)
            if not page.records:
                break
            oldest = min(date.fromisoformat(str(r["date"])) for r in page.records)
            nxt = page.next_until
            if oldest <= stop or nxt is None:
                break
            if until is not None and nxt >= until:
                log.warning("%s %s: 일별 커서가 과거로 진행하지 않아 중단합니다 (%s)", kind, key, nxt)
                break
            until = nxt

        report.total = store.count_daily(kind, key)
        report.oldest = store.earliest_daily(kind, key)
        report.newest = store.latest_daily(kind, key)
        return report
