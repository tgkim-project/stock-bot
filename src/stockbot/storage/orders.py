"""주문·체결·페이퍼 계좌 저장소.

주문은 브로커에 보내기 **전에** 먼저 기록한다(write-ahead). 프로세스가 죽어도 무엇을 보냈는지 남는다.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from stockbot.clock import KST
from stockbot.domain import Fill
from stockbot.oms.state import OPEN_STATUSES, ManagedOrder


def _epoch(dt: datetime) -> int:
    if dt.tzinfo is None:
        raise ValueError("timezone 없는 시각은 저장할 수 없습니다")
    return int(dt.timestamp())


def _dt(v: int) -> datetime:
    return datetime.fromtimestamp(v, KST)


def _dec(v: str | None) -> Decimal | None:
    return None if v is None else Decimal(v)


def _s(v: Decimal | None) -> str | None:
    return None if v is None else str(v)


@dataclass(frozen=True)
class PaperAccount:
    name: str
    currency: str
    initial_cash: Decimal
    created_at: datetime


_ORDER_COLS = (
    "client_order_id, strategy, broker, broker_order_id, symbol, side, order_type, quantity, limit_price, "
    "status, filled_qty, avg_fill_price, reason, error, created_at, updated_at"
)


class OrderStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ── 주문 ──────────────────────────────────────────────
    def insert(self, o: ManagedOrder) -> None:
        with self._conn:
            self._conn.execute(
                f"INSERT INTO orders ({_ORDER_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    o.client_order_id, o.strategy, o.broker, o.broker_order_id, o.symbol, o.side, o.order_type,
                    str(o.quantity), _s(o.limit_price), o.status, str(o.filled_qty), _s(o.avg_fill_price),
                    o.reason, o.error, _epoch(o.created_at), _epoch(o.updated_at),
                ),
            )

    def update(self, o: ManagedOrder) -> None:
        with self._conn:
            cur = self._conn.execute(
                "UPDATE orders SET broker_order_id=?, status=?, filled_qty=?, avg_fill_price=?, error=?, updated_at=? "
                "WHERE client_order_id=?",
                (
                    o.broker_order_id, o.status, str(o.filled_qty), _s(o.avg_fill_price), o.error,
                    _epoch(o.updated_at), o.client_order_id,
                ),
            )
            if cur.rowcount != 1:
                raise KeyError(f"주문 기록이 없습니다: {o.client_order_id}")

    def _row(self, r: tuple) -> ManagedOrder:
        (cid, strategy, broker, boid, symbol, side, otype, qty, limit, status, filled, avg, reason, error, c, u) = r
        return ManagedOrder(
            client_order_id=cid, strategy=strategy, broker=broker, broker_order_id=boid, symbol=symbol,
            side=side, order_type=otype, quantity=Decimal(qty), limit_price=_dec(limit), status=status,
            filled_qty=Decimal(filled), avg_fill_price=_dec(avg), reason=reason, error=error,
            created_at=_dt(c), updated_at=_dt(u),
        )

    def get(self, client_order_id: str) -> ManagedOrder | None:
        r = self._conn.execute(
            f"SELECT {_ORDER_COLS} FROM orders WHERE client_order_id=?", (client_order_id,)
        ).fetchone()
        return self._row(r) if r else None

    def load_open(self, broker: str, strategy: str) -> list[ManagedOrder]:
        marks = ",".join("?" * len(OPEN_STATUSES))
        rows = self._conn.execute(
            f"SELECT {_ORDER_COLS} FROM orders WHERE broker=? AND strategy=? AND status IN ({marks}) "
            "ORDER BY created_at",
            (broker, strategy, *sorted(OPEN_STATUSES)),
        ).fetchall()
        return [self._row(r) for r in rows]

    def count_since(self, broker: str, strategy: str, since: datetime) -> int:
        """since 이후 생성된 주문 수 (호출 한도 규칙용)."""
        return self._conn.execute(
            "SELECT COUNT(*) FROM orders WHERE broker=? AND strategy=? AND created_at>=?",
            (broker, strategy, _epoch(since)),
        ).fetchone()[0]

    # ── 체결 ──────────────────────────────────────────────
    def add_fill(self, fill: Fill, *, client_order_id: str, broker: str, strategy: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO fills (client_order_id, broker, strategy, symbol, side, quantity, price, commission, tax, ts) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    client_order_id, broker, strategy, fill.symbol, fill.side, str(fill.quantity), str(fill.price),
                    str(fill.commission), str(fill.tax), _epoch(fill.ts),
                ),
            )

    def load_fills(self, broker: str, strategy: str) -> list[Fill]:
        rows = self._conn.execute(
            "SELECT symbol, side, quantity, price, ts, commission, tax, client_order_id FROM fills "
            "WHERE broker=? AND strategy=? ORDER BY id",
            (broker, strategy),
        ).fetchall()
        return [
            Fill(sym, side, Decimal(q), Decimal(p), _dt(ts), Decimal(c), Decimal(t), cid)
            for sym, side, q, p, ts, c, t, cid in rows
        ]

    # ── 페이퍼 계좌 ───────────────────────────────────────
    def paper_account(self, name: str) -> PaperAccount | None:
        r = self._conn.execute(
            "SELECT name, currency, initial_cash, created_at FROM paper_accounts WHERE name=?", (name,)
        ).fetchone()
        return PaperAccount(r[0], r[1], Decimal(r[2]), _dt(r[3])) if r else None

    def create_paper_account(self, name: str, currency: str, initial_cash: Decimal, now: datetime) -> PaperAccount:
        with self._conn:
            self._conn.execute(
                "INSERT INTO paper_accounts (name, currency, initial_cash, created_at) VALUES (?,?,?,?)",
                (name, currency, str(initial_cash), _epoch(now)),
            )
        return PaperAccount(name, currency, Decimal(initial_cash), now)

    def reset_paper(self, name: str) -> None:
        """페이퍼 계좌와 그 전략의 페이퍼 주문·체결을 지운다."""
        with self._conn:
            self._conn.execute("DELETE FROM fills WHERE broker='paper' AND strategy=?", (name,))
            self._conn.execute("DELETE FROM orders WHERE broker='paper' AND strategy=?", (name,))
            self._conn.execute("DELETE FROM paper_accounts WHERE name=?", (name,))
