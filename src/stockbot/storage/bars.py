"""봉 데이터 저장소."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from stockbot.clock import KST
from stockbot.data.bars import Bar

_COLUMNS = "symbol, ts, open, high, low, close, volume, currency"


def _epoch(dt: datetime) -> int:
    if dt.tzinfo is None:
        raise ValueError("timezone 없는 시각은 저장할 수 없습니다")
    return int(dt.timestamp())


def _from_epoch(value: int | None) -> datetime | None:
    return None if value is None else datetime.fromtimestamp(value, KST)


def _row_to_bar(row: tuple) -> Bar:
    symbol, ts, o, h, l, c, v, cur = row
    return Bar(
        symbol=symbol,
        ts=datetime.fromtimestamp(ts, KST),
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(l),
        close=Decimal(c),
        volume=Decimal(v),
        currency=cur,
    )


class BarStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ---- 봉 ---------------------------------------------------------------

    def upsert(self, interval: str, bars: Iterable[Bar]) -> int:
        """봉을 저장한다. 같은 (종목, 주기, 시각)이 있으면 새 값으로 덮어쓴다."""
        rows = [
            (b.symbol, interval, _epoch(b.ts), str(b.open), str(b.high), str(b.low), str(b.close),
             str(b.volume), b.currency)
            for b in bars
        ]
        if not rows:
            return 0
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO bars (symbol, interval, ts, open, high, low, close, volume, currency)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (symbol, interval, ts) DO UPDATE SET
                    open = excluded.open, high = excluded.high, low = excluded.low,
                    close = excluded.close, volume = excluded.volume, currency = excluded.currency
                """,
                rows,
            )
        return len(rows)

    def get(self, symbol: str, interval: str, ts: datetime) -> Bar | None:
        row = self._conn.execute(
            f"SELECT {_COLUMNS} FROM bars WHERE symbol = ? AND interval = ? AND ts = ?",
            (symbol, interval, _epoch(ts)),
        ).fetchone()
        return _row_to_bar(row) if row else None

    def load(
        self,
        symbol: str,
        interval: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[Bar]:
        """시간 오름차순으로 돌려준다. limit 을 주면 [start, end] 안에서 가장 최근 limit 개."""
        where = ["symbol = ?", "interval = ?"]
        params: list[object] = [symbol, interval]
        if start is not None:
            where.append("ts >= ?")
            params.append(_epoch(start))
        if end is not None:
            where.append("ts <= ?")
            params.append(_epoch(end))
        sql = f"SELECT {_COLUMNS} FROM bars WHERE {' AND '.join(where)} ORDER BY ts DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_bar(r) for r in reversed(rows)]

    def latest_ts(self, symbol: str, interval: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT MAX(ts) FROM bars WHERE symbol = ? AND interval = ?", (symbol, interval)
        ).fetchone()
        return _from_epoch(row[0])

    def earliest_ts(self, symbol: str, interval: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT MIN(ts) FROM bars WHERE symbol = ? AND interval = ?", (symbol, interval)
        ).fetchone()
        return _from_epoch(row[0])

    def count(self, symbol: str, interval: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM bars WHERE symbol = ? AND interval = ?", (symbol, interval)
        ).fetchone()
        return int(row[0])

    def delete(self, symbol: str, interval: str) -> int:
        """종목·주기의 봉과 수집 상태를 모두 지운다 (수정주가 변경 시 재수집용)."""
        with self._conn:
            cur = self._conn.execute("DELETE FROM bars WHERE symbol = ? AND interval = ?", (symbol, interval))
            self._conn.execute("DELETE FROM sync_state WHERE symbol = ? AND interval = ?", (symbol, interval))
        return cur.rowcount

    # ---- 수집 상태 ----------------------------------------------------------

    def complete_since(self, symbol: str, interval: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT complete_since FROM sync_state WHERE symbol = ? AND interval = ?", (symbol, interval)
        ).fetchone()
        return _from_epoch(row[0]) if row else None

    def mark_complete_since(self, symbol: str, interval: str, since: datetime) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO sync_state (symbol, interval, complete_since) VALUES (?, ?, ?)
                ON CONFLICT (symbol, interval) DO UPDATE SET complete_since = excluded.complete_since
                """,
                (symbol, interval, _epoch(since)),
            )

    def mark_synced(self, symbol: str, interval: str, at: datetime) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO sync_state (symbol, interval, last_synced_at) VALUES (?, ?, ?)
                ON CONFLICT (symbol, interval) DO UPDATE SET last_synced_at = excluded.last_synced_at
                """,
                (symbol, interval, _epoch(at)),
            )

    def last_synced_at(self, symbol: str, interval: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT last_synced_at FROM sync_state WHERE symbol = ? AND interval = ?", (symbol, interval)
        ).fetchone()
        return _from_epoch(row[0]) if row else None
