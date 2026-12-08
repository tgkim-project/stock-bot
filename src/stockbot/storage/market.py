"""모델 학습용 시장 데이터 저장소 (data/market.db, M7).

거래 DB(stockbot.db)와 파일을 나눠, 돌고 있는 봇의 스키마를 건드리지 않는다.
- bars / sync_state: 지수 봉 (KOSPI·KOSDAQ). 거래 DB 와 같은 구조라 BarStore 를 그대로 쓴다.
  1분봉 ts 는 종목 봉과 같은 '봉 종료 시각'으로 맞춰 저장한다.
- daily_series: 일별 시계열 원본 JSON (종목 투자자별 매매동향·프로그램매매, 시장 투자자별 매매대금).
  당일 기록은 저녁까지 잠정치라 다음 수집 때 덮어쓴다. 해석은 모델 쪽에서 한다.
- ranking_snapshots: 랭킹 스냅숏 (집계 시각별).
- listed_stocks: 상장 종목 목록 (v2). 날짜별 거래대금 순위의 후보 (data/universe.py).
  종목 일봉도 bars 에 같이 둔다 (interval='1d').
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from stockbot.storage.db import MIGRATIONS as TRADING_MIGRATIONS
from stockbot.toss.models import ListedStock, RankingPage

MARKET_MIGRATIONS: list[str] = [
    # v1: 지수 봉(거래 DB v1 과 같은 표) + 일별 시계열 + 랭킹
    TRADING_MIGRATIONS[0]
    + """
    CREATE TABLE daily_series (
        kind       TEXT    NOT NULL,     -- 'stock_investor' | 'program' | 'market_investor'
        key        TEXT    NOT NULL,     -- 종목 코드 또는 KOSPI / KOSDAQ
        date       TEXT    NOT NULL,     -- YYYY-MM-DD (매매 기준일)
        updated_at INTEGER,              -- 원본 updatedAt (epoch 초, 없으면 NULL)
        fetched_at INTEGER NOT NULL,
        data       TEXT    NOT NULL,     -- 원본 기록 JSON
        PRIMARY KEY (kind, key, date)
    ) WITHOUT ROWID;

    CREATE TABLE ranking_snapshots (
        type           TEXT    NOT NULL,
        duration       TEXT    NOT NULL,
        ranked_at      INTEGER NOT NULL,  -- epoch 초
        rank           INTEGER NOT NULL,
        symbol         TEXT    NOT NULL,
        last_price     TEXT    NOT NULL,
        base_price     TEXT    NOT NULL,
        change_rate    TEXT,
        trading_volume TEXT    NOT NULL,
        trading_amount TEXT    NOT NULL,
        PRIMARY KEY (type, duration, ranked_at, rank)
    ) WITHOUT ROWID;
    """,
    # v2: 상장 종목 목록
    """
    CREATE TABLE listed_stocks (
        symbol        TEXT    PRIMARY KEY,
        market        TEXT    NOT NULL,      -- KOSPI | KOSDAQ ...
        name          TEXT    NOT NULL,
        security_type TEXT    NOT NULL,      -- STOCK, ETF, REIT ...
        is_common     INTEGER NOT NULL,      -- 1 = 보통주
        updated_at    INTEGER NOT NULL       -- epoch 초
    ) WITHOUT ROWID;
    """,
]

DAILY_KINDS = ("stock_investor", "program", "market_investor")


def connect_market(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current > len(MARKET_MIGRATIONS):
        raise RuntimeError(f"market DB 스키마 버전({current})이 코드({len(MARKET_MIGRATIONS)})보다 새것입니다")
    for version, sql in enumerate(MARKET_MIGRATIONS[current:], start=current + 1):
        conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
    return conn


def _epoch(value: str | None) -> int | None:
    if not value:
        return None
    return int(datetime.fromisoformat(value).timestamp())


@dataclass(frozen=True)
class RankingRow:
    rank: int
    symbol: str
    last_price: Decimal
    change_rate: Decimal | None
    trading_amount: Decimal


class MarketStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ---- 일별 시계열 --------------------------------------------------------

    def upsert_daily(self, kind: str, key: str, records: Iterable[dict], fetched_at: datetime) -> int:
        if kind not in DAILY_KINDS:
            raise ValueError(f"알 수 없는 kind: {kind}")
        fetched = int(fetched_at.timestamp())
        rows = [
            (kind, key, str(r["date"]), _epoch(r.get("updatedAt")), fetched, json.dumps(r, ensure_ascii=False))
            for r in records
        ]
        if not rows:
            return 0
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO daily_series (kind, key, date, updated_at, fetched_at, data) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (kind, key, date) DO UPDATE SET
                    updated_at = excluded.updated_at, fetched_at = excluded.fetched_at, data = excluded.data
                """,
                rows,
            )
        return len(rows)

    def latest_daily(self, kind: str, key: str) -> date | None:
        row = self._conn.execute(
            "SELECT MAX(date) FROM daily_series WHERE kind = ? AND key = ?", (kind, key)
        ).fetchone()
        return date.fromisoformat(row[0]) if row and row[0] else None

    def earliest_daily(self, kind: str, key: str) -> date | None:
        row = self._conn.execute(
            "SELECT MIN(date) FROM daily_series WHERE kind = ? AND key = ?", (kind, key)
        ).fetchone()
        return date.fromisoformat(row[0]) if row and row[0] else None

    def load_daily(self, kind: str, key: str, since: date | None = None) -> list[tuple[date, dict]]:
        rows = self._conn.execute(
            "SELECT date, data FROM daily_series WHERE kind = ? AND key = ? AND date >= ? ORDER BY date",
            (kind, key, (since or date.min).isoformat()),
        ).fetchall()
        return [(date.fromisoformat(d), json.loads(js)) for d, js in rows]

    def count_daily(self, kind: str, key: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM daily_series WHERE kind = ? AND key = ?", (kind, key)
        ).fetchone()[0]

    # ---- 상장 목록 -----------------------------------------------------------

    def save_listed(self, market: str, items: Iterable[ListedStock], at: datetime) -> int:
        """그 마켓 목록을 통째로 바꾼다 (상장폐지 종목은 빠진다)."""
        rows = [(i.symbol, market, i.name, i.security_type, int(i.is_common_share), int(at.timestamp()))
                for i in items]
        with self._conn:
            self._conn.execute("DELETE FROM listed_stocks WHERE market = ?", (market,))
            self._conn.executemany(
                "INSERT OR REPLACE INTO listed_stocks (symbol, market, name, security_type, is_common, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    def listed(self, market: str | None = None) -> list[str]:
        sql, args = "SELECT symbol FROM listed_stocks", ()
        if market is not None:
            sql, args = sql + " WHERE market = ?", (market,)
        return [r[0] for r in self._conn.execute(sql + " ORDER BY symbol", args)]

    # ---- 랭킹 ---------------------------------------------------------------

    def save_ranking(self, ranking_type: str, duration: str, page: RankingPage) -> int:
        if page.ranked_at is None or not page.rankings:
            return 0
        at = int(page.ranked_at.timestamp())
        rows = [
            (ranking_type, duration, at, r.rank, r.symbol, str(r.price.last_price), str(r.price.base_price),
             None if r.price.change_rate is None else str(r.price.change_rate),
             str(r.trading_volume), str(r.trading_amount))
            for r in page.rankings
        ]
        with self._conn:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO ranking_snapshots
                (type, duration, ranked_at, rank, symbol, last_price, base_price, change_rate,
                 trading_volume, trading_amount) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)

    def latest_ranking(self, ranking_type: str, duration: str) -> list[RankingRow]:
        rows = self._conn.execute(
            """
            SELECT rank, symbol, last_price, change_rate, trading_amount FROM ranking_snapshots
            WHERE type = ? AND duration = ? AND ranked_at = (
                SELECT MAX(ranked_at) FROM ranking_snapshots WHERE type = ? AND duration = ?
            ) ORDER BY rank
            """,
            (ranking_type, duration, ranking_type, duration),
        ).fetchall()
        return [
            RankingRow(rk, sym, Decimal(lp), None if cr is None else Decimal(cr), Decimal(amt))
            for rk, sym, lp, cr, amt in rows
        ]
