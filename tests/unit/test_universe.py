"""그날그날 거래대금 순위 (data/universe.py)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from stockbot.clock import KST
from stockbot.data.bars import Bar
from stockbot.data.universe import by_frequency, daily_turnover, rank_by_day, stock_symbols, stock_universe
from stockbot.storage import BarStore
from stockbot.storage.market import connect_market

D = [date(2026, 3, 2) + timedelta(days=i) for i in range(6)]


def test_rank_uses_only_previous_days():
    # B 는 D2 당일에만 폭증 → D2 순위에는 반영 안 되고 D3 부터 반영
    t = {
        D[0]: {"A": 100.0, "B": 10.0},
        D[1]: {"A": 100.0, "B": 10.0},
        D[2]: {"A": 100.0, "B": 10_000.0},
        D[3]: {"A": 100.0, "B": 10.0},
    }
    r = rank_by_day(t, top=1, lookback=2)
    assert D[0] not in r and D[1] not in r  # 직전 2거래일이 모자람
    assert r[D[2]] == ["A"]
    assert r[D[3]] == ["B"]


def test_rank_window_drops_old_days_and_missing_counts_zero():
    t = {
        D[0]: {"A": 1000.0},
        D[1]: {"B": 50.0},
        D[2]: {"B": 50.0},
        D[3]: {"A": 1.0, "B": 50.0},
    }
    r = rank_by_day(t, top=5, lookback=2)
    assert r[D[2]] == ["A", "B"]  # 창 D0(A 1000) + D1(B 50)
    assert r[D[3]] == ["B"]  # 창이 D1·D2 → A 는 0 이라 빠짐


def test_rank_since_and_validation():
    t = {d: {"A": 1.0e9} for d in D}
    assert min(rank_by_day(t, top=3, lookback=1, since=D[4])) == D[4]
    with pytest.raises(ValueError):
        rank_by_day(t, top=0)


def test_by_frequency_orders_most_used_first():
    u = {D[0]: ["A", "B"], D[1]: ["C", "B"], D[2]: ["B"]}
    assert by_frequency(u) == ["B", "A", "C"]  # B 3회, A·C 1회 (최고 순위 같음 → 코드순)


def _day_bar(sym: str, day: date, close: str, volume: str) -> Bar:
    ts = datetime(day.year, day.month, day.day, tzinfo=KST)
    p = Decimal(close)
    return Bar(symbol=sym, ts=ts, open=p, high=p, low=p, close=p, volume=Decimal(volume), currency="KRW")


def test_stock_universe_from_market_db_skips_index():
    conn = connect_market(":memory:")
    store = BarStore(conn)
    for d in D:
        store.upsert("1d", [
            _day_bar("005930", d, "70000", "1000"),
            _day_bar("000660", d, "100", "10"),
            _day_bar("KOSPI", d, "2500", "999999999"),  # 지수는 후보 아님
        ])
    assert sorted(stock_symbols(conn)) == ["000660", "005930"]
    assert daily_turnover(conn, ["000660"])[D[0]] == {"000660": 1000.0}
    u = stock_universe(conn, top=1, lookback=2)
    assert u[D[2]] == ["005930"]
    assert set(u) == set(D[2:])
