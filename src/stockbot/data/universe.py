"""그날그날의 거래대금 순위로 종목 고르기 (M7).

학습 대상 종목을 '오늘' 순위로 고르면 과거 3년 내내 오늘 잘나가는 종목만 보는 셈이라 성적이 부풀려진다.
그래서 날짜마다 그날 아침에 알 수 있었던 정보(직전 거래일까지의 거래대금)로 상위 종목을 고른다.

- 거래대금 ≈ 일봉 종가 × 거래량 (수정주가 기준, 순위용 근사치)
- D 일 순위 = D 직전 `lookback` 거래일의 평균 거래대금 (거래 없던 날은 0). D 당일 값은 쓰지 않는다.
- 일봉은 data/market.db 의 bars (interval='1d'). 지수(KOSPI·KOSDAQ) 같은 비종목은 symbols 로 걸러 넘길 것.
"""

from __future__ import annotations

import sqlite3
from collections import Counter, deque
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime

from stockbot.clock import KST


def daily_turnover(conn: sqlite3.Connection, symbols: Iterable[str] | None = None) -> dict[date, dict[str, float]]:
    """날짜 → {종목: 거래대금}. symbols 가 있으면 그 종목만."""
    wanted = None if symbols is None else set(symbols)
    out: dict[date, dict[str, float]] = {}
    rows = conn.execute(
        "SELECT symbol, ts, CAST(close AS REAL) * CAST(volume AS REAL) FROM bars WHERE interval = '1d'"
    )
    for sym, ts, amount in rows:
        if wanted is not None and sym not in wanted:
            continue
        day = datetime.fromtimestamp(ts, KST).date()
        out.setdefault(day, {})[sym] = amount or 0.0
    return out


def rank_by_day(
    turnover: Mapping[date, Mapping[str, float]],
    *,
    top: int,
    lookback: int = 5,
    since: date | None = None,
) -> dict[date, list[str]]:
    """날짜 → 그날 아침 기준 거래대금 상위 top 종목 (순위순).

    첫 lookback 거래일은 직전 기록이 모자라 건너뛴다.
    """
    if top < 1 or lookback < 1:
        raise ValueError("top, lookback 은 1 이상")
    days = sorted(turnover)
    window: deque[Mapping[str, float]] = deque(maxlen=lookback)
    sums: Counter[str] = Counter()
    out: dict[date, list[str]] = {}
    for day in days:
        if len(window) == lookback and (since is None or day >= since):
            # 1원 이하는 0 취급 (더하고 빼기를 반복한 부동소수 오차)
            ranked = sorted(((v, s) for s, v in sums.items() if v > 1.0), key=lambda x: (-x[0], x[1]))
            out[day] = [s for _, s in ranked[:top]]
        if len(window) == lookback:
            for s, v in window[0].items():
                sums[s] -= v
        today = turnover[day]
        window.append(today)
        for s, v in today.items():
            sums[s] += v
    return out


def by_frequency(universe: Mapping[date, Sequence[str]]) -> list[str]:
    """순위에 든 날이 많은 종목부터 (같으면 최고 순위가 높은 순, 그다음 코드순).

    수집이 중간에 끊겨도 가장 자주 쓰이는 종목부터 채워지도록 하는 순서.
    """
    count: Counter[str] = Counter()
    best: dict[str, int] = {}
    for names in universe.values():
        for i, s in enumerate(names):
            count[s] += 1
            best[s] = min(best.get(s, i), i)
    return sorted(count, key=lambda s: (-count[s], best[s], s))


def stock_symbols(conn: sqlite3.Connection) -> list[str]:
    """순위 후보 종목: 상장 목록(보통 주식)이 있으면 그것, 없으면 일봉이 있는 국내 종목 코드 전부."""
    try:
        rows = conn.execute(
            "SELECT symbol FROM listed_stocks WHERE security_type = 'STOCK' AND is_common = 1"
        ).fetchall()
    except sqlite3.OperationalError:  # 상장 목록 표가 없는 옛 DB
        rows = []
    if rows:
        return [r[0] for r in rows]
    found = conn.execute("SELECT DISTINCT symbol FROM bars WHERE interval = '1d'").fetchall()
    return [r[0] for r in found if r[0][:1].isdigit()]


def stock_universe(
    conn: sqlite3.Connection, *, top: int, lookback: int = 5, since: date | None = None
) -> dict[date, list[str]]:
    """market.db 일봉으로 날짜별 거래대금 상위 top 종목."""
    return rank_by_day(daily_turnover(conn, stock_symbols(conn)), top=top, lookback=lookback, since=since)
