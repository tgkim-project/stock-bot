"""실시간 봉 피드: REST 캔들을 주기적으로 받아 **완성된** 봉만 내보낸다.

웹소켓 체결은 유실될 수 있고 누적 거래량도 없어서(공식 문서) 봉을 만드는 데 쓰지 않는다.
대신 1분마다 REST 1분봉(또는 일봉)을 받아 확정된 봉으로 N분봉을 만든다.
현재가(체결 가격)는 웹소켓으로 따로 받는다.

- N분봉 버킷은 종료 시각이 지났고, 마지막 1분봉이 도착했거나 종료 후 60초가 지나면 완성으로 본다.
- 시작할 때 warmup() 으로 전략에 필요한 과거 봉을 채운다.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from stockbot.clock import now_utc
from stockbot.data.bars import Bar, Timeframe, resample
from stockbot.market import bar_is_final
from stockbot.toss.models import CandlePage
from stockbot.toss.rest import MAX_CANDLES, TossRestClient

log = logging.getLogger(__name__)

LATE_TOLERANCE = timedelta(seconds=60)  # 버킷 마지막 1분봉이 안 와도 이만큼 지나면 완성 처리
MAX_WARMUP_PAGES = 30


class LiveBarFeed:
    def __init__(
        self,
        rest: TossRestClient,
        symbols: Sequence[str],
        timeframe: Timeframe,
        *,
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self._rest = rest
        self.symbols = list(symbols)
        self.timeframe = timeframe
        self._clock = clock
        self._interval = timeframe.base_interval
        self._last: dict[str, datetime] = {}
        self._minutes: dict[str, dict[datetime, Bar]] = {s: {} for s in self.symbols}
        self.requests = 0

    @property
    def last_bar_ts(self) -> datetime | None:
        """지금까지 내보낸 가장 최근 완성 봉의 시각 (모든 종목 중)."""
        return max(self._last.values(), default=None)

    @property
    def poll_interval(self) -> float:
        """다음 poll 까지 초 (분봉 60초, 일봉 5분)."""
        return 300.0 if self.timeframe.is_daily else 60.0

    def seconds_until_next_poll(self, now: datetime | None = None, delay: float = 3.0) -> float:
        """분봉: 다음 정각 분 + delay 초. 일봉: poll_interval."""
        if self.timeframe.is_daily:
            return self.poll_interval
        now = now or self._clock()
        into_minute = now.second + now.microsecond / 1e6
        return max(0.5, 60.0 - into_minute + delay)

    async def _page(self, symbol: str, count: int, before: datetime | None = None) -> CandlePage:
        self.requests += 1
        return await self._rest.candles(symbol, self._interval, count=count, before=before, adjusted=True)

    def _final(self, symbol: str, page: CandlePage, now: datetime) -> list[Bar]:
        return [
            Bar.from_candle(symbol, c)
            for c in page.candles
            if bar_is_final(symbol, self._interval, c.timestamp, now)
        ]

    def _complete_buckets(self, symbol: str, now: datetime) -> list[Bar]:
        minutes = self.timeframe.minutes
        assert minutes is not None
        buf = self._minutes[symbol]
        if not buf:
            return []
        out = []
        for b in resample(list(buf.values()), minutes):
            if b.ts > now:
                continue  # 아직 진행 중인 버킷
            if b.ts in buf or now >= b.ts + LATE_TOLERANCE:
                out.append(b)
        return out

    def _prune(self, symbol: str) -> None:
        minutes = self.timeframe.minutes or 1
        last = self._last.get(symbol)
        if last is None:
            return
        keep_after = last - timedelta(minutes=minutes * 2)
        buf = self._minutes[symbol]
        for ts in [ts for ts in buf if ts <= keep_after]:
            del buf[ts]

    async def warmup(self, bars_needed: int) -> dict[str, list[Bar]]:
        """종목별로 완성 봉을 최소 bars_needed 개(가능한 만큼) 받아 돌려준다. 이후 poll 은 그 다음 봉부터."""
        now = self._clock()
        result: dict[str, list[Bar]] = {}
        minutes = self.timeframe.minutes
        need_base = bars_needed if minutes is None else (bars_needed + 1) * minutes
        need_base = max(need_base, 1)
        for sym in self.symbols:
            collected: dict[datetime, Bar] = {}
            before: datetime | None = None
            for _ in range(MAX_WARMUP_PAGES):
                page = await self._page(sym, min(MAX_CANDLES, need_base + 5), before)
                for b in self._final(sym, page, now):
                    collected[b.ts] = b
                if len(collected) >= need_base or page.next_before is None or not page.candles:
                    break
                if before is not None and page.next_before >= before:
                    break
                before = page.next_before
            base = sorted(collected.values(), key=lambda b: b.ts)
            if minutes is None:
                bars = base
            else:
                self._minutes[sym] = {b.ts: b for b in base}
                bars = self._complete_buckets(sym, now)[1:]  # 첫 버킷은 중간부터 받았을 수 있다
            if bars:
                self._last[sym] = bars[-1].ts
            result[sym] = bars[-bars_needed:] if bars_needed > 0 else []
            self._prune(sym)
        return result

    async def poll(self) -> list[Bar]:
        """새로 완성된 봉 (시각 → 종목 순)."""
        now = self._clock()
        out: list[Bar] = []
        minutes = self.timeframe.minutes
        count = 5 if minutes is None else min(MAX_CANDLES, minutes * 2 + 5)
        for sym in self.symbols:
            page = await self._page(sym, count)
            final = self._final(sym, page, now)
            last = self._last.get(sym)
            if minutes is None:
                new = sorted((b for b in final if last is None or b.ts > last), key=lambda b: b.ts)
            else:
                buf = self._minutes[sym]
                for b in final:
                    buf[b.ts] = b
                new = [b for b in self._complete_buckets(sym, now) if last is None or b.ts > last]
            if new:
                self._last[sym] = new[-1].ts
                out.extend(new)
            self._prune(sym)
        out.sort(key=lambda b: (b.ts, b.symbol))
        return out
