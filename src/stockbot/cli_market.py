"""모델 학습용 시장 데이터 수집 CLI (M7, 조회만).

    stockbot sync-market --top 30 --candles

1. 지수 KOSPI·KOSDAQ 일봉·1분봉            → data/market.db
2. 시장 투자자별 매매대금 (KOSPI·KOSDAQ)     → data/market.db
3. 랭킹 스냅숏 (거래대금·상승·하락, 1일)      → data/market.db
4. 대상 종목 = --symbols + 거래대금 상위 --top (투자 유의 제외)
   종목별 투자자별 매매동향·프로그램매매       → data/market.db
5. --candles 면 대상 종목 1분봉                → data/stockbot.db (sync-data 와 같은 수집기)

토큰은 data/token.json 캐시를 쓴다. 다른 봇이 돌고 있으면 토큰이 살아 있을 때만 실행할 것 (클라이언트당 토큰 1개).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime

import httpx

from stockbot.check import Printer, explain
from stockbot.clock import KST, kst_midnight, now_utc
from stockbot.cli_data import _FATAL, _describe, default_since
from stockbot.config import AppConfig, ConfigError, Secrets
from stockbot.data.history import CandleSyncer
from stockbot.data.market_sync import DailyReport, DailySeriesSyncer, IndexCandleSyncer
from stockbot.storage import BarStore, connect
from stockbot.storage.market import MarketStore, connect_market
from stockbot.toss.client import TossClient
from stockbot.toss.errors import TossError
from stockbot.toss.rest import INDEX_SYMBOLS

UNIVERSE_RANKING = "MARKET_TRADING_AMOUNT"
SNAPSHOT_RANKINGS = ("MARKET_TRADING_AMOUNT", "TOP_GAINERS", "TOP_LOSERS")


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
    bad = [s for s in symbols if not s[:1].isdigit()]
    if bad:
        out(f"국내 종목만 지원합니다: {', '.join(bad)}")
        return 2

    today = clock().astimezone(KST).date()
    since_1m = since or default_since(config, "1m", today)
    since_1d = since or default_since(config, "1d", today)
    failures = 0

    mconn = connect_market(config.market_db_path)
    tconn = connect(config.db_path) if candles else None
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

            try:
                out(f"시장 데이터 수집 → {config.market_db_path} (분봉 {since_1m} 이후, 일별 {since_1d} 이후)")
                for sym in INDEX_SYMBOLS:
                    await step(f"지수 {sym} 일봉", index_bars(sym, "1d", since_1d))
                    await step(f"지수 {sym} 1분봉", index_bars(sym, "1m", since_1m))
                    await step(f"시장 수급 {sym}", daily("market_investor", sym, since_1d))
                for kind in SNAPSHOT_RANKINGS:
                    await step(f"랭킹 {kind}", ranking(kind))

                universe = list(dict.fromkeys(s.strip() for s in symbols))
                if top:
                    ranked = [r.symbol for r in mstore.latest_ranking(UNIVERSE_RANKING, "1d") if r.symbol[:1].isdigit()]
                    universe += [s for s in ranked[:top] if s not in universe]
                out(f"대상 종목 {len(universe)}개: {' '.join(universe) if universe else '(없음)'}")
                for sym in universe:
                    await step(f"{sym} 투자자별", daily("stock_investor", sym, since_1d))
                    await step(f"{sym} 프로그램", daily("program", sym, since_1d))

                if candles and universe:
                    assert tconn is not None
                    syncer = CandleSyncer(rest, BarStore(tconn), clock=clock)
                    for sym in universe:
                        await step(
                            f"{sym} 1분봉", _describe_async(syncer.sync(sym, "1m", kst_midnight(since_1m)))
                        )
            except _FATAL:
                out("[SKIP] 나머지 - 인증/접속 문제라 중단합니다")
    finally:
        mconn.close()
        if tconn is not None:
            tconn.close()
    return 1 if failures else 0


async def _describe_async(coro) -> str:
    return _describe(await coro)
