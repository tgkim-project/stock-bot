from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from stockbot.clock import KST
from stockbot.data.bars import Bar
from stockbot.storage import BarStore, connect
from stockbot.storage.db import MIGRATIONS, migrate

T0 = datetime(2026, 12, 1, tzinfo=KST)


def bar(day: int, close: str = "100", symbol: str = "005930") -> Bar:
    c = Decimal(close)
    return Bar(symbol, T0 + timedelta(days=day), c, c, c, c, Decimal("10"), "KRW")


@pytest.fixture
def store():
    conn = connect(":memory:")
    yield BarStore(conn)
    conn.close()


def test_migration_is_idempotent(tmp_path):
    conn = connect(tmp_path / "x" / "db.sqlite")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    assert migrate(conn) == len(MIGRATIONS)
    conn.close()


def test_upsert_overwrites_and_roundtrips_decimals(store):
    store.upsert("1d", [bar(0, "185.25"), bar(1, "0.000123")])
    store.upsert("1d", [bar(1, "200")])
    got = store.load("005930", "1d")
    assert [b.close for b in got] == [Decimal("185.25"), Decimal("200")]
    assert got[0].ts == T0 and got[0].ts.tzinfo is not None


def test_latest_earliest_count(store):
    assert store.latest_ts("005930", "1d") is None
    store.upsert("1d", [bar(3), bar(1), bar(2)])
    store.upsert("1d", [bar(9, symbol="000660")])
    assert store.earliest_ts("005930", "1d") == T0 + timedelta(days=1)
    assert store.latest_ts("005930", "1d") == T0 + timedelta(days=3)
    assert store.count("005930", "1d") == 3
    assert store.count("005930", "1m") == 0


def test_load_limit_returns_most_recent_in_ascending_order(store):
    store.upsert("1d", [bar(i) for i in range(10)])
    got = store.load("005930", "1d", limit=3)
    assert [b.ts.day for b in got] == [8, 9, 10]
    ranged = store.load("005930", "1d", start=T0 + timedelta(days=2), end=T0 + timedelta(days=4))
    assert len(ranged) == 3


def test_get_and_delete(store):
    store.upsert("1d", [bar(0), bar(1)])
    store.mark_complete_since("005930", "1d", T0)
    assert store.get("005930", "1d", T0 + timedelta(days=1)).close == Decimal("100")
    assert store.get("005930", "1d", T0 + timedelta(days=5)) is None
    assert store.delete("005930", "1d") == 2
    assert store.count("005930", "1d") == 0
    assert store.complete_since("005930", "1d") is None


def test_sync_state(store):
    assert store.complete_since("005930", "1d") is None
    store.mark_synced("005930", "1d", datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc))
    assert store.complete_since("005930", "1d") is None  # 동기화 시각만 기록됨
    store.mark_complete_since("005930", "1d", T0)
    assert store.complete_since("005930", "1d") == T0
    assert store.last_synced_at("005930", "1d") == datetime(2026, 12, 7, 10, 0, tzinfo=KST)


def test_naive_datetime_rejected(store):
    naive = Bar("005930", datetime(2026, 12, 1), *(Decimal(1),) * 5, "KRW")
    with pytest.raises(ValueError):
        store.upsert("1d", [naive])
