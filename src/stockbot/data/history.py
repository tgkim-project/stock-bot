"""과거 캔들 증분 수집 → DB.

토스 캔들 API: 요청당 최대 200개, 최신 → 과거 순, `nextBefore` 커서로 과거 방향 페이지네이션.

수집 규칙
1. 진행 중인 봉은 저장하지 않는다 (값이 아직 바뀜).
   - 1m: 종료 시각(ts)이 현재 이후면 제외
   - 1d: 거래일(그 시장 현지 날짜)이 오늘 이후면 제외 → 일봉은 다음 날부터 저장된다
2. 증분 수집: 최신부터 받아 이미 저장된 마지막 봉을 지나 `overlap` 개만큼 겹칠 때까지 받는다.
   겹친 구간은 새 값으로 덮어써서 늦게 반영된 체결도 바로잡는다.
3. 수정주가 변경 감지: 겹친 구간 중 가장 오래된 봉의 종가가 저장값과 다르면
   액면분할·배당락 등으로 과거 가격 전체가 다시 계산된 것이므로 종목 전체를 지우고 다시 받는다.
   (섞어 두면 분할 전후 가격이 한 시계열에 섞여 백테스트가 망가진다)
4. 중단 대비: 과거 구간을 끝까지 받은 뒤에만 `complete_since` 를 기록한다.
   중간에 끊겼으면 다음 실행 때 가장 오래된 저장 봉부터 이어서 과거를 채운다.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from stockbot.clock import ensure_aware, now_utc
from stockbot.data.bars import Bar
from stockbot.market import bar_is_final
from stockbot.storage.bars import BarStore
from stockbot.toss.models import CandlePage
from stockbot.toss.rest import MAX_CANDLES, TossRestClient

log = logging.getLogger(__name__)

INTERVALS = ("1m", "1d")
DEFAULT_OVERLAP: dict[str, int] = {"1m": 30, "1d": 5}


@dataclass
class SyncReport:
    symbol: str
    interval: str
    requests: int = 0
    upserted: int = 0
    reset: bool = False  # 수정주가 변경으로 전체 재수집했는지
    total: int = 0
    oldest: datetime | None = None
    newest: datetime | None = None


class CandleSyncer:
    def __init__(
        self,
        rest: TossRestClient,
        store: BarStore,
        *,
        clock: Callable[[], datetime] = now_utc,
        overlap: Mapping[str, int] | None = None,
    ) -> None:
        self._rest = rest
        self._store = store
        self._clock = clock
        self._overlap = dict(DEFAULT_OVERLAP if overlap is None else overlap)

    async def sync(self, symbol: str, interval: str, since: datetime) -> SyncReport:
        """since 이후 구간이 DB 에 빠짐없이 있도록 맞춘다."""
        if interval not in INTERVALS:
            raise ValueError(f"interval 은 {INTERVALS} 중 하나여야 합니다 (다른 주기는 리샘플링)")
        since = ensure_aware(since)
        now = self._clock()
        report = SyncReport(symbol, interval)
        store = self._store

        latest = store.latest_ts(symbol, interval)
        if latest is not None:
            consistent = await self._sync_recent(symbol, interval, latest, report, now)
            if not consistent:
                log.warning("%s %s: 수정주가가 바뀌어 저장된 봉을 지우고 다시 받습니다", symbol, interval)
                store.delete(symbol, interval)
                report.reset = True
                latest = None

        if latest is None:
            await self._fetch_back(symbol, interval, None, since, report, now)
            store.mark_complete_since(symbol, interval, since)
        else:
            complete = store.complete_since(symbol, interval)
            if complete is None or complete > since:
                earliest = store.earliest_ts(symbol, interval)
                await self._fetch_back(symbol, interval, earliest, since, report, now)
                store.mark_complete_since(symbol, interval, since)

        store.mark_synced(symbol, interval, now)
        report.total = store.count(symbol, interval)
        report.oldest = store.earliest_ts(symbol, interval)
        report.newest = store.latest_ts(symbol, interval)
        return report

    # ---- 내부 -------------------------------------------------------------

    def _is_final(self, symbol: str, interval: str, ts: datetime, now: datetime) -> bool:
        return bar_is_final(symbol, interval, ts, now)

    async def _page(self, symbol: str, interval: str, before: datetime | None, report: SyncReport) -> CandlePage:
        report.requests += 1
        return await self._rest.candles(symbol, interval, count=MAX_CANDLES, before=before, adjusted=True)

    async def _sync_recent(
        self, symbol: str, interval: str, latest: datetime, report: SyncReport, now: datetime
    ) -> bool:
        """최신 봉을 받아 저장하고, 기존 데이터와 일관적이면 True."""
        need = self._overlap[interval]
        overlapped = 0
        deepest: tuple[Bar, Bar | None] | None = None  # (새로 받은 봉, 덮어쓰기 전 저장값)
        cursor: datetime | None = None

        while True:
            page = await self._page(symbol, interval, cursor, report)
            if not page.candles:
                break
            bars = [Bar.from_candle(symbol, c) for c in page.candles]
            old = [b for b in bars if b.ts <= latest]
            if old:
                oldest_overlap = min(old, key=lambda b: b.ts)
                deepest = (oldest_overlap, self._store.get(symbol, interval, oldest_overlap.ts))
                overlapped += len(old)
            final = [b for b in bars if self._is_final(symbol, interval, b.ts, now)]
            report.upserted += self._store.upsert(interval, final)

            if overlapped >= need:
                break
            nxt = page.next_before
            if nxt is None or (cursor is not None and nxt >= cursor):
                break
            cursor = nxt

        if deepest is None:
            return True
        fresh, stored = deepest
        if stored is None:
            return True  # 비교할 저장값이 없음 (공백 구간)
        return fresh.close == stored.close

    async def _fetch_back(
        self,
        symbol: str,
        interval: str,
        before: datetime | None,
        stop_at: datetime,
        report: SyncReport,
        now: datetime,
    ) -> None:
        """before 부터 과거 방향으로 stop_at 까지 (또는 데이터가 끝날 때까지) 받는다."""
        cursor = before
        while True:
            page = await self._page(symbol, interval, cursor, report)
            if not page.candles:
                return
            bars = [
                Bar.from_candle(symbol, c)
                for c in page.candles
                if c.timestamp >= stop_at and self._is_final(symbol, interval, c.timestamp, now)
            ]
            report.upserted += self._store.upsert(interval, bars)

            oldest = min(c.timestamp for c in page.candles)
            nxt = page.next_before
            if oldest < stop_at or nxt is None:
                return
            if cursor is not None and nxt >= cursor:
                log.warning("%s %s: 캔들 커서가 과거로 진행하지 않아 중단합니다 (%s)", symbol, interval, nxt)
                return
            cursor = nxt
