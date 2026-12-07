from datetime import datetime

import pytest

from stockbot.toss.backoff import backoff_delay
from stockbot.toss.ratelimit import KST, RateLimiter

from tests.conftest import NON_PEAK, FakeTime


def _limiter(fake: FakeTime, *, safety=1.0, limits=None, now=NON_PEAK) -> RateLimiter:
    return RateLimiter(safety, limits, clock=fake.monotonic, sleep=fake.sleep, now_kst=lambda: now)


async def test_burst_then_wait():
    fake = FakeTime()
    rl = _limiter(fake, limits={"G": 2})
    await rl.acquire("G")
    await rl.acquire("G")
    assert fake.sleeps == []  # 용량 2 만큼은 즉시
    await rl.acquire("G")
    assert sum(fake.sleeps) == pytest.approx(0.5)  # 2/s → 0.5초 대기


async def test_safety_factor_applied():
    rl = _limiter(FakeTime(), safety=0.7)
    assert rl.effective_limit("ORDER") == pytest.approx(7.0)
    assert rl.effective_limit("ACCOUNT") == pytest.approx(0.7)


def test_peak_window_lowers_order_info():
    peak = datetime(2026, 12, 7, 9, 5, tzinfo=KST)
    after = datetime(2026, 12, 7, 9, 10, tzinfo=KST)
    assert _limiter(FakeTime(), now=peak).effective_limit("ORDER_INFO") == 3
    assert _limiter(FakeTime(), now=after).effective_limit("ORDER_INFO") == 6
    assert _limiter(FakeTime(), now=peak).effective_limit("MARKET_DATA") == 15


def test_server_header_can_only_lower_limit():
    rl = _limiter(FakeTime())
    rl.update_from_headers("MARKET_DATA", {"X-RateLimit-Limit": "5"})
    assert rl.effective_limit("MARKET_DATA") == 5
    rl.update_from_headers("MARKET_DATA", {"X-RateLimit-Limit": "100"})
    assert rl.effective_limit("MARKET_DATA") == 15


async def test_penalize_blocks_group():
    fake = FakeTime()
    rl = _limiter(fake)
    rl.penalize("ORDER", 3.0)
    await rl.acquire("ORDER")
    assert sum(fake.sleeps) >= 3.0


async def test_remaining_zero_header_penalizes():
    fake = FakeTime()
    rl = _limiter(fake)
    rl.update_from_headers("STOCK", {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1.5"})
    await rl.acquire("STOCK")
    assert sum(fake.sleeps) >= 1.5


async def test_unknown_group_rejected():
    rl = _limiter(FakeTime())
    with pytest.raises(ValueError):
        await rl.acquire("NOPE")


def test_invalid_safety_factor():
    with pytest.raises(ValueError):
        RateLimiter(0)


def test_backoff_grows_and_caps():
    assert backoff_delay(1, rng=lambda: 1.0) == 1.0
    assert backoff_delay(3, rng=lambda: 1.0) == 4.0
    assert backoff_delay(20, rng=lambda: 1.0) == 30.0
    assert backoff_delay(2, rng=lambda: 0.0) == 1.0  # jitter 하한 0.5배
