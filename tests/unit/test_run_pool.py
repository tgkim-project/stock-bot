"""종목 동시 수집 (cli_market.run_pool)."""

from __future__ import annotations

import asyncio

import pytest

from stockbot.cli_market import run_pool
from stockbot.toss.errors import InvalidClientError

ITEMS = [f"{i:06d}" for i in range(10)]


async def test_runs_all_with_at_most_n_at_once():
    running = peak = 0
    seen: list[tuple[int, str]] = []

    async def fn(i: int, sym: str) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        seen.append((i, sym))
        running -= 1

    assert await run_pool(ITEMS, 3, fn) == 0
    assert peak == 3
    assert sorted(seen) == list(enumerate(ITEMS))  # 순번도 원래 자리 그대로


async def test_one_worker_keeps_order():
    seen: list[str] = []

    async def fn(_: int, sym: str) -> None:
        await asyncio.sleep(0)
        seen.append(sym)

    assert await run_pool(ITEMS, 1, fn) == 0
    assert seen == ITEMS


async def test_stop_returns_not_started_count():
    done: list[str] = []

    async def fn(_: int, sym: str) -> None:
        await asyncio.sleep(0)
        done.append(sym)

    left = await run_pool(ITEMS, 2, fn, stop=lambda: len(done) >= 4)
    assert len(done) + left == len(ITEMS)
    assert 4 <= len(done) <= 5  # 멈춘 시점에 진행 중이던 것은 끝까지 한다


async def test_fatal_stops_new_items_and_reraises():
    started: list[str] = []

    async def fn(_: int, sym: str) -> None:
        started.append(sym)
        await asyncio.sleep(0)
        if sym == ITEMS[1]:
            raise InvalidClientError("bad client", status=401)

    with pytest.raises(InvalidClientError):
        await run_pool(ITEMS, 2, fn)
    assert len(started) <= 3


async def test_other_errors_propagate():
    async def fn(_: int, sym: str) -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await run_pool(ITEMS[:1], 2, fn)


async def test_empty():
    async def fn(_: int, sym: str) -> None:
        raise AssertionError

    assert await run_pool([], 4, fn) == 0
