"""데이터 관련 CLI 명령.

    stockbot sync-data 005930 000660 --interval 1d --since 2021-01-01
    stockbot bars 005930 --timeframe 5m --limit 20
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal

from stockbot.check import Printer, explain
from stockbot.clock import KST, kst_midnight, now_utc
from stockbot.config import AppConfig, ConfigError, Secrets
from stockbot.data.bars import Bar, parse_timeframe, resample
from stockbot.data.history import CandleSyncer, SyncReport
from stockbot.storage import BarStore, connect
from stockbot.toss.client import TossClient
from stockbot.toss.errors import InvalidClientError, IpNotAllowedError, TokenRevokedError, TossError

# 이 오류가 나면 다른 종목도 똑같이 실패하므로 바로 멈춘다
_FATAL = (InvalidClientError, IpNotAllowedError, TokenRevokedError)


def default_since(config: AppConfig, interval: str, today: date) -> date:
    days = config.history.minute_lookback_days if interval == "1m" else config.history.daily_lookback_days
    return today - timedelta(days=days)


def _fmt_ts(ts: datetime | None, interval: str) -> str:
    if ts is None:
        return "-"
    local = ts.astimezone(KST)
    return f"{local:%Y-%m-%d}" if interval == "1d" else f"{local:%Y-%m-%d %H:%M}"


def _describe(r: SyncReport) -> str:
    text = (
        f"요청 {r.requests}회, 저장 {r.upserted:,}건, 보유 {r.total:,}건 "
        f"({_fmt_ts(r.oldest, r.interval)} ~ {_fmt_ts(r.newest, r.interval)})"
    )
    if r.reset:
        text += " [수정주가 변경 감지 → 전체 재수집]"
    return text


async def run_sync(
    config: AppConfig,
    secrets: Secrets,
    symbols: Sequence[str],
    interval: str,
    since: date | None = None,
    *,
    out: Printer = print,
    clock: Callable[[], datetime] = now_utc,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    try:
        secrets.require_credentials()
    except ConfigError as e:
        out(f"[FAIL] 자격증명 - {e}")
        return 1

    today = clock().astimezone(KST).date()
    since_dt = kst_midnight(since or default_since(config, interval, today))
    failures = 0

    conn = connect(config.db_path)
    try:
        store = BarStore(conn)
        async with TossClient(config.toss, secrets, token_cache=config.token_cache_path, sleep=sleep) as toss:
            syncer = CandleSyncer(toss.rest, store, clock=clock)
            out(f"캔들 수집: {interval}, {since_dt:%Y-%m-%d} 이후, {len(symbols)}종목 → {config.db_path}")
            for raw in symbols:
                symbol = raw.strip()
                try:
                    report = await syncer.sync(symbol, interval, since_dt)
                except (TossError, ValueError) as e:
                    failures += 1
                    out(f"[FAIL] {symbol} - {explain(e)}")
                    if isinstance(e, _FATAL):
                        out("[SKIP] 나머지 종목 - 인증/접속 문제라 중단합니다")
                        break
                    continue
                out(f"[OK  ] {symbol} - {_describe(report)}")
    finally:
        conn.close()
    return 1 if failures else 0


def _num(value: Decimal) -> str:
    return f"{value.normalize():,f}"


def _row(bar: Bar, daily: bool) -> str:
    ts = bar.ts.astimezone(KST)
    when = f"{ts:%Y-%m-%d}" if daily else f"{ts:%Y-%m-%d %H:%M}"
    cols = (bar.open, bar.high, bar.low, bar.close)
    return f"{when:<16}" + "".join(f"{_num(v):>14}" for v in cols) + f"{_num(bar.volume):>16}"


def run_bars(config: AppConfig, symbol: str, timeframe: str, limit: int, *, out: Printer = print) -> int:
    try:
        tf = parse_timeframe(timeframe)
    except ValueError as e:
        out(str(e))
        return 2
    if limit < 1:
        out("--limit 은 1 이상이어야 합니다")
        return 2
    if not config.db_path.exists():
        out(f"DB 가 없습니다: {config.db_path} — 먼저 stockbot sync-data 를 실행하세요")
        return 1

    conn = connect(config.db_path)
    try:
        store = BarStore(conn)
        if tf.is_daily:
            bars = store.load(symbol, "1d", limit=limit)
        else:
            assert tf.minutes is not None
            # 버킷이 잘리지 않게 한 버킷만큼 더 읽고, 맨 앞(잘렸을 수 있는) 버킷은 버린다
            raw = store.load(symbol, "1m", limit=(limit + 1) * tf.minutes)
            bars = resample(raw, tf.minutes)[-limit:]
    finally:
        conn.close()

    if not bars:
        out(f"{symbol} {tf.base_interval} 데이터가 없습니다 — stockbot sync-data {symbol} --interval {tf.base_interval}")
        return 1

    header = f"{'시각':<16}" + "".join(f"{h:>14}" for h in ("시가", "고가", "저가", "종가")) + f"{'거래량':>16}"
    out(f"{symbol} {tf} ({bars[0].currency})")
    out(header)
    for bar in bars:
        out(_row(bar, tf.is_daily))
    return 0
