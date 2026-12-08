"""모델 학습용 시장 데이터 수집 CLI (M7, 조회만).

    stockbot sync-market --top 30 --candles
    stockbot sync-market --listed-daily --pit-top 200 --candles --deadline 22:20

1. 지수 KOSPI·KOSDAQ 일봉·1분봉            → data/market.db
2. 시장 투자자별 매매대금 (KOSPI·KOSDAQ)     → data/market.db
3. 랭킹 스냅숏 (거래대금·상승·하락, 1일)      → data/market.db
4. 대상 종목 = --symbols + 거래대금 상위 --top (투자 유의 제외)
   종목별 투자자별 매매동향·프로그램매매       → data/market.db
   --listed-daily 면 그 전에 KOSPI·KOSDAQ 보통 주식 목록과 전 종목 일봉 → data/market.db
   --pit-top N 이면 날짜별 거래대금 상위 N (그날 아침 기준, data/universe.py) 에 한 번이라도 든 종목도 대상.
   자주 든 종목부터 받는다.
5. --candles 면 대상 종목 1분봉                → data/market.db (sync-data 와 같은 수집기)
   학습용 분봉은 양이 많아 거래 DB(매일 백업됨)에 넣지 않는다.
6. --deadline HH:MM (KST) 이 지나면 다음 종목을 시작하지 않는다. 받다 만 과거치는 다음 실행이 이어 받는다.
7. --concurrency N 이면 종목 일봉·종목별 수집을 N 종목씩 동시에 한다 (기본 1).
   호출 한도는 그대로 지켜지지만, 같은 앱 키를 쓰는 다른 봇과 한도를 나눠 쓰므로 장중에는 1 로 둘 것.

토큰은 data/token.json 캐시를 쓴다. 다른 봇이 돌고 있으면 토큰이 살아 있을 때만 실행할 것 (클라이언트당 토큰 1개).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, time

import httpx

from stockbot.check import Printer, explain
from stockbot.clock import KST, kst_midnight, now_utc
from stockbot.cli_data import _FATAL, _describe, default_since
from stockbot.config import AppConfig, ConfigError, Secrets
from stockbot.data.history import CandleSyncer
from stockbot.data.market_sync import DailyReport, DailySeriesSyncer, IndexCandleSyncer
from stockbot.data.universe import by_frequency, stock_universe
from stockbot.storage import BarStore
from stockbot.storage.market import MarketStore, connect_market
from stockbot.toss.client import TossClient
from stockbot.toss.errors import TossError
from stockbot.toss.rest import INDEX_SYMBOLS

UNIVERSE_RANKING = "MARKET_TRADING_AMOUNT"
SNAPSHOT_RANKINGS = ("MARKET_TRADING_AMOUNT", "TOP_GAINERS", "TOP_LOSERS")
KR_MARKETS = ("KOSPI", "KOSDAQ")
MAX_PIT_TOP = 1000
MAX_CONCURRENCY = 8


def _daily_text(r: DailyReport) -> str:
    return f"요청 {r.requests}회, 저장 {r.upserted:,}건, 보유 {r.total:,}일 ({r.oldest or '-'} ~ {r.newest or '-'})"


async def run_sync_market(
    config: AppConfig,
    secrets: Secrets,
    *,
    symbols: Sequence[str] = (),
    top: int = 0,
    since: date | None = None,
    candles: bool = False,
    listed_daily: bool = False,
    pit_top: int = 0,
    deadline: time | None = None,
    concurrency: int = 1,
    out: Printer = print,
    clock: Callable[[], datetime] = now_utc,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    try:
        secrets.require_credentials()
    except ConfigError as e:
        out(f"[FAIL] 자격증명 - {e}")
        return 1
    if not 0 <= top <= 100:
        out("--top 은 0~100")
        return 2
    if not 0 <= pit_top <= MAX_PIT_TOP:
        out(f"--pit-top 은 0~{MAX_PIT_TOP}")
        return 2
    if not 1 <= concurrency <= MAX_CONCURRENCY:
        out(f"--concurrency 는 1~{MAX_CONCURRENCY}")
        return 2
    bad = [s for s in symbols if not s[:1].isdigit()]
    if bad:
        out(f"국내 종목만 지원합니다: {', '.join(bad)}")
        return 2

    today = clock().astimezone(KST).date()
    since_1m = since or default_since(config, "1m", today)
    since_1d = since or default_since(config, "1d", today)
    failures = 0

    def past_deadline() -> bool:
        return deadline is not None and clock().astimezone(KST).time() >= deadline

    mconn = connect_market(config.market_db_path)
    try:
        mstore = MarketStore(mconn)
        async with TossClient(
            config.toss, secrets, token_cache=config.token_cache_path, transport=transport, sleep=sleep
        ) as toss:
            rest = toss.rest

            async def step(label: str, coro: Awaitable[str]) -> bool:
                nonlocal failures
                try:
                    out(f"[OK  ] {label} - {await coro}")
                    return True
                except (TossError, ValueError) as e:
                    failures += 1
                    out(f"[FAIL] {label} - {explain(e) if isinstance(e, TossError) else e}")
                    if isinstance(e, _FATAL):
                        raise
                    return False

            async def index_bars(sym: str, interval: str, start: date) -> str:
                syncer = IndexCandleSyncer(rest, BarStore(mconn), clock=clock)
                return _describe(await syncer.sync(sym, interval, kst_midnight(start)))

            async def daily(kind: str, key: str, start: date) -> str:
                syncer = DailySeriesSyncer(rest, mstore, clock=clock)
                return _daily_text(await syncer.sync(kind, key, start))

            async def ranking(kind: str) -> str:
                page = await rest.rankings(kind, duration="1d", exclude_caution=kind == UNIVERSE_RANKING)
                n = mstore.save_ranking(kind, "1d", page)
                at = page.ranked_at.astimezone(KST).strftime("%m-%d %H:%M") if page.ranked_at else "-"
                return f"{n}종목 (집계 {at})"

            async def listing(market: str, found: list[str]) -> str:
                items = await rest.stocks_all(market, security_type="STOCK", common_share=True)
                n = mstore.save_listed(market, items, clock())
                found.extend(i.symbol for i in items)
                return f"보통 주식 {n}종목"

            async def stock_daily_bars(names: Sequence[str]) -> None:
                nonlocal failures
                syncer = CandleSyncer(rest, BarStore(mconn), clock=clock)
                done = failed = requests = 0

                async def one(_: int, sym: str) -> None:
                    nonlocal done, failed, requests, failures
                    try:
                        requests += (await syncer.sync(sym, "1d", kst_midnight(since_1d))).requests
                        done += 1
                    except (TossError, ValueError) as e:
                        failed += 1
                        failures += 1
                        out(f"[FAIL] {sym} 일봉 - {explain(e) if isinstance(e, TossError) else e}")
                        if isinstance(e, _FATAL):
                            raise
                    if (done + failed) % 200 == 0:
                        out(f"       종목 일봉 {done + failed}/{len(names)} (요청 {requests}회)")

                left = await run_pool(names, concurrency, one, stop=past_deadline)
                if left:
                    out(f"[STOP] 종목 일봉 - 마감 {deadline:%H:%M} 지남, 남은 {left}종목은 다음 실행에서")
                    return
                out(f"[{'OK  ' if not failed else 'FAIL'}] 종목 일봉 - {done}종목, 실패 {failed}, 요청 {requests}회")

            try:
                out(f"시장 데이터 수집 → {config.market_db_path} (분봉 {since_1m} 이후, 일별 {since_1d} 이후)")
                for sym in INDEX_SYMBOLS:
                    await step(f"지수 {sym} 일봉", index_bars(sym, "1d", since_1d))
                    await step(f"지수 {sym} 1분봉", index_bars(sym, "1m", since_1m))
                    await step(f"시장 수급 {sym}", daily("market_investor", sym, since_1d))
                for kind in SNAPSHOT_RANKINGS:
                    await step(f"랭킹 {kind}", ranking(kind))

                if listed_daily:
                    found: list[str] = []
                    for market in KR_MARKETS:
                        await step(f"상장 목록 {market}", listing(market, found))
                    await stock_daily_bars(sorted(set(found)))

                universe = list(dict.fromkeys(s.strip() for s in symbols))
                if top:
                    ranked = [r.symbol for r in mstore.latest_ranking(UNIVERSE_RANKING, "1d") if r.symbol[:1].isdigit()]
                    universe += [s for s in ranked[:top] if s not in universe]
                if pit_top:
                    by_day = stock_universe(mconn, top=pit_top, since=since_1m)
                    pit = by_frequency(by_day)
                    have = set(universe)
                    universe += [s for s in pit if s not in have]
                    span = f"{min(by_day)} ~ {max(by_day)}" if by_day else "일봉 없음"
                    out(f"날짜별 거래대금 상위 {pit_top}: {len(by_day)}일 ({span}), 한 번이라도 든 종목 {len(pit)}개")
                shown = " ".join(universe[:40]) + (f" ... 외 {len(universe) - 40}개" if len(universe) > 40 else "")
                out(f"대상 종목 {len(universe)}개: {shown if universe else '(없음)'}")

                syncer = CandleSyncer(rest, BarStore(mconn), clock=clock) if candles else None

                async def per_symbol(i: int, sym: str) -> None:
                    await step(f"{sym} 투자자별", daily("stock_investor", sym, since_1d))
                    await step(f"{sym} 프로그램", daily("program", sym, since_1d))
                    if syncer is not None:
                        await step(
                            f"{sym} 1분봉 ({i + 1}/{len(universe)})",
                            _describe_async(syncer.sync(sym, "1m", kst_midnight(since_1m))),
                        )

                left = await run_pool(universe, concurrency, per_symbol, stop=past_deadline)
                if left:
                    out(f"[STOP] 마감 {deadline:%H:%M} 지남 → 남은 {left}종목은 다음 실행에서")
            except _FATAL:
                out("[SKIP] 나머지 - 인증/접속 문제라 중단합니다")
    finally:
        mconn.close()
    return 1 if failures else 0


async def _describe_async(coro) -> str:
    return _describe(await coro)


async def run_pool(
    items: Sequence[str],
    workers: int,
    fn: Callable[[int, str], Awaitable[None]],
    *,
    stop: Callable[[], bool] = lambda: False,
) -> int:
    """items 를 workers 개씩 동시에 처리하고, 시작하지 못한 개수를 돌려준다.

    - 호출 한도는 TossClient 의 그룹별 토큰 버킷이 지키므로, 여기서는 동시에 몇 개를 기다릴지만 정한다
      (요청을 하나씩 보내면 응답 대기 시간 때문에 한도의 절반도 못 쓴다).
    - stop() 이 참이 되면 새 항목을 시작하지 않는다 (진행 중인 것은 끝까지 한다).
    - 인증/접속 오류(_FATAL)가 나면 새 항목을 멈추고, 진행 중인 것이 끝난 뒤 그 오류를 다시 던진다.
    """
    pending = iter(enumerate(items))
    started = 0
    fatal: BaseException | None = None

    async def worker() -> None:
        nonlocal started, fatal
        for i, item in pending:  # 이터레이터를 같이 써서 다음 항목을 나눠 가진다
            if fatal is not None or stop():
                return
            started += 1
            try:
                await fn(i, item)
            except _FATAL as e:
                fatal = e
                return

    await asyncio.gather(*(worker() for _ in range(max(1, min(workers, len(items))))))
    if fatal is not None:
        raise fatal
    return len(items) - started
