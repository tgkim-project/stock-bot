"""API 그룹별 호출 한도 제어 (토큰 버킷).

토스 API 는 클라이언트 × API 그룹 단위로 초당 요청 수가 제한된다.
- 기본 한도는 공식 문서 표를 따르고, 안전계수(기본 0.7)를 곱해 여유를 둔다.
- 09:00~09:10 KST 피크 시간에는 ORDER_INFO 한도가 3/s 로 낮아진다.
- 응답 헤더 X-RateLimit-Limit 이 더 낮으면 그 값을 따른다.
- 429 를 받으면 해당 그룹을 Retry-After 동안 막는다.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, time as dtime

from stockbot.clock import KST

log = logging.getLogger(__name__)

# 공식 문서 Rate Limits 표 (초당 최대 요청 수). 변경될 수 있으므로 응답 헤더로 보정한다.
DEFAULT_LIMITS: dict[str, float] = {
    "AUTH": 5,
    "ACCOUNT": 1,
    "ASSET": 5,
    "TRANSACTION": 5,
    "STOCK": 5,
    "STOCK_ALL": 1,
    "STOCK_TRADING_TREND": 10,
    "MARKET_INFO": 3,
    "MARKET_DATA": 15,
    "MARKET_DATA_CHART": 20,
    "RANKING": 5,
    "MARKET_INDICATOR_PRICE": 10,
    "MARKET_INDICATOR": 10,
    "MARKET_INDICATOR_CHART": 5,
    "SECTOR": 5,
    "SECTOR_RANKING": 5,
    "ORDER": 10,
    "ORDER_HISTORY": 5,
    "ORDER_INFO": 6,
    "CONDITIONAL_ORDER": 5,
    "CONDITIONAL_ORDER_HISTORY": 10,
}

PEAK_LIMITS: dict[str, float] = {"ORDER": 10, "ORDER_INFO": 3}
PEAK_START = dtime(9, 0)
PEAK_END = dtime(9, 10)

MIN_RATE = 0.1  # 어떤 경우에도 0 으로 떨어지지 않게


class TokenBucket:
    def __init__(self, rate: float, clock: Callable[[], float]) -> None:
        self._clock = clock
        self.rate = rate
        self.capacity = max(1.0, rate)
        self._tokens = self.capacity
        self._updated = clock()

    def _refill(self) -> None:
        now = self._clock()
        elapsed = max(0.0, now - self._updated)
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
        self._updated = now

    def set_rate(self, rate: float) -> None:
        if rate == self.rate:
            return
        self._refill()
        self.rate = rate
        self.capacity = max(1.0, rate)
        self._tokens = min(self._tokens, self.capacity)

    def try_acquire(self) -> float:
        """토큰 1개 소비를 시도한다. 성공하면 0, 실패하면 기다려야 할 초를 돌려준다."""
        self._refill()
        if self._tokens >= 1.0 - 1e-9:  # 부동소수점 오차(0.9999999…)로 아주 짧은 대기를 반복하지 않게
            self._tokens = max(0.0, self._tokens - 1.0)
            return 0.0
        return (1.0 - self._tokens) / self.rate

    def drain(self) -> None:
        self._refill()
        self._tokens = 0.0


def _now_kst() -> datetime:
    return datetime.now(KST)


class RateLimiter:
    def __init__(
        self,
        safety_factor: float = 0.7,
        limits: Mapping[str, float] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        now_kst: Callable[[], datetime] = _now_kst,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not 0 < safety_factor <= 1:
            raise ValueError("safety_factor 는 (0, 1] 범위여야 합니다")
        self._safety = safety_factor
        self._limits = dict(DEFAULT_LIMITS if limits is None else limits)
        self._server_limits: dict[str, float] = {}
        self._blocked_until: dict[str, float] = {}
        self._buckets: dict[str, TokenBucket] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._clock = clock
        self._now_kst = now_kst
        self._sleep = sleep

    def _check_group(self, group: str) -> None:
        if group not in self._limits:
            raise ValueError(f"알 수 없는 Rate Limits 그룹: {group}")

    def is_peak(self) -> bool:
        t = self._now_kst().astimezone(KST).time()
        return PEAK_START <= t < PEAK_END

    def effective_limit(self, group: str) -> float:
        self._check_group(group)
        limit = self._limits[group]
        if group in self._server_limits:
            limit = min(limit, self._server_limits[group])
        if group in PEAK_LIMITS and self.is_peak():
            limit = min(limit, PEAK_LIMITS[group])
        return max(MIN_RATE, limit * self._safety)

    def _bucket(self, group: str) -> TokenBucket:
        bucket = self._buckets.get(group)
        rate = self.effective_limit(group)
        if bucket is None:
            bucket = TokenBucket(rate, self._clock)
            self._buckets[group] = bucket
        else:
            bucket.set_rate(rate)
        return bucket

    async def acquire(self, group: str) -> None:
        """그룹 한도 안에서 요청 1건을 보낼 수 있을 때까지 기다린다."""
        self._check_group(group)
        lock = self._locks.setdefault(group, asyncio.Lock())
        async with lock:
            while True:
                blocked = self._blocked_until.get(group, 0.0) - self._clock()
                if blocked > 0:
                    await self._sleep(blocked)
                    continue
                wait = self._bucket(group).try_acquire()
                if wait <= 0:
                    return
                await self._sleep(wait)

    def penalize(self, group: str, seconds: float) -> None:
        """429 등으로 그룹 호출을 잠시 멈춘다."""
        self._check_group(group)
        until = self._clock() + max(0.0, seconds)
        self._blocked_until[group] = max(self._blocked_until.get(group, 0.0), until)
        if group in self._buckets:
            self._buckets[group].drain()

    def update_from_headers(self, group: str, headers: Mapping[str, str]) -> None:
        """응답 헤더(X-RateLimit-*)로 한도를 보정한다."""
        self._check_group(group)
        raw_limit = headers.get("X-RateLimit-Limit")
        if raw_limit is not None:
            try:
                server_limit = float(raw_limit)
            except ValueError:
                server_limit = None
            if server_limit is not None and server_limit > 0:
                if self._server_limits.get(group) != server_limit and server_limit < self._limits[group]:
                    log.info("서버가 %s 그룹 한도를 %s/s 로 알려와 따릅니다", group, server_limit)
                self._server_limits[group] = server_limit
        remaining = headers.get("X-RateLimit-Remaining")
        reset = headers.get("X-RateLimit-Reset")
        if remaining is not None and reset is not None:
            try:
                if float(remaining) <= 0:
                    self.penalize(group, float(reset))
            except ValueError:
                pass
