"""운영 부품: 일일 결과 저장·리포트, DB 백업, 킬스위치 해제, 주문 연속 거부, 시장 날짜."""

from datetime import date, datetime, timedelta
from decimal import Decimal

from stockbot.broker import BrokerRejected
from stockbot.clock import KST
from stockbot.config import RiskConfig
from stockbot.domain import Fill
from stockbot.market import NEW_YORK, market_date
from stockbot.portfolio import Portfolio
from stockbot.report import build_daily, format_daily, format_history
from stockbot.risk import KillSwitch, RiskManager
from stockbot.storage import connect
from stockbot.storage.db import MIGRATIONS, backup
from stockbot.storage.orders import DailyResult, OrderStore

from tests.unit.test_oms import Env, buy

D = Decimal


def test_market_date_uses_local_day():
    t = datetime(2026, 12, 8, 1, 0, tzinfo=KST)  # 뉴욕 12-07 11:00
    assert market_date("AAPL", t) == date(2026, 12, 7)
    assert market_date("005930", t) == date(2026, 12, 8)


def test_risk_day_boundary_follows_market_timezone(tmp_path):
    rm = RiskManager(RiskConfig(), KillSwitch(tmp_path / "K"), None, None, ["AAPL"], "USD", tz=NEW_YORK)
    rm.record(datetime(2026, 12, 7, 23, 50, tzinfo=KST))  # 뉴욕 12-07 09:50
    rm.record(datetime(2026, 12, 8, 0, 10, tzinfo=KST))  # KST 날짜는 바뀌었지만 뉴욕은 같은 날
    assert rm.orders_today == 2


def _fill(side, qty, price, ts, fee="1"):
    return Fill("AAPL", side, D(qty), D(price), ts, D(fee), D(0), "x")


def test_build_daily_counts_only_that_market_day():
    pf = Portfolio(D(10_000), "USD")
    day1 = datetime(2026, 12, 7, 23, 40, tzinfo=KST)  # 뉴욕 12-07
    pf.apply_fill(_fill("BUY", 10, 100, day1))
    pf.apply_fill(_fill("SELL", 5, 110, day1 + timedelta(hours=1)))  # 뉴욕 12-07, KST 로는 12-08
    pf.apply_fill(_fill("SELL", 5, 90, day1 + timedelta(days=1)))  # 뉴욕 12-08
    r = build_daily(
        broker="paper", strategy="s", day=date(2026, 12, 7), tz=NEW_YORK, portfolio=pf,
        prices={}, start_equity=D(10_000), orders=2,
    )
    assert r.fills == 2 and r.fees == D(2)
    assert r.realized_pnl == D(50) - D(1) - D("0.5")  # (110-100)*5 - 매도비용 - 매수비용 절반
    text = format_daily(r, pf, {}, kill_reason="테스트")
    assert "[일일 리포트] s 2026-12-07 (paper)" in text and "주문 2건, 체결 2건" in text
    assert "보유 종목 없음" in text and "킬스위치 작동 중: 테스트" in text


def test_daily_results_roundtrip_and_history(tmp_path):
    conn = connect(tmp_path / "db.sqlite")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 3
    store = OrderStore(conn)
    now = datetime(2026, 12, 8, 6, 5, tzinfo=KST)
    for i, eq in enumerate(["10100", "10050.5"]):
        store.save_daily(
            DailyResult("paper", "s", date(2026, 12, 7 + i), "USD", D(10_000) if i == 0 else None, D(eq), D(9_000),
                        D("12.5"), D("0.4"), 3, 2),
            now,
        )
    store.save_daily(  # 같은 날 다시 저장하면 덮어쓴다
        DailyResult("paper", "s", date(2026, 12, 8), "USD", D(10_100), D(10_200), D(9_000), D(0), D(0), 1, 0), now
    )
    rows = store.load_daily("paper", "s")
    assert [r.day.day for r in rows] == [7, 8] and rows[1].end_equity == D(10_200) and rows[1].change == D(100)
    table = format_history(rows)
    assert len(table) == 3 and "+1.00%" in table[1] and "+0.99%" in table[2]
    store.reset_paper("s")
    assert store.load_daily("paper", "s") == []
    conn.close()


def test_backup_keeps_latest_n(tmp_path):
    conn = connect(tmp_path / "db.sqlite")
    dest = tmp_path / "backup"
    for d in ("20261201", "20261202", "20261203"):
        backup(conn, dest, d, keep=2)
    names = sorted(p.name for p in dest.iterdir())
    assert names == ["stockbot-20261202.db", "stockbot-20261203.db"]
    copy = connect(dest / names[-1])
    assert copy.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    copy.close()
    assert backup(conn, dest, "x", keep=0) is None
    conn.close()


def test_kill_switch_clear(tmp_path):
    k = KillSwitch(tmp_path / "KILL", clock=lambda: datetime(2026, 12, 8, tzinfo=KST))
    assert k.clear() is None
    k.trip("원인")
    assert k.clear().endswith("원인") and not k.active


class RejectingBroker:
    name = "paper"

    def set_listener(self, listener):
        pass

    async def submit(self, order):
        raise BrokerRejected("잔고 부족")


async def test_consecutive_broker_rejections_trip_kill_switch(tmp_path):
    e = Env(tmp_path, broker=RejectingBroker())
    e.oms.max_consecutive_errors = 3
    for i in range(2):
        e.clock.t += timedelta(seconds=10)
        assert (await e.oms.submit(buy(), e.acct())).status == "REJECTED"
    assert not e.kill.active and e.oms.consecutive_errors == 2
    e.clock.t += timedelta(seconds=10)
    await e.oms.submit(buy(), e.acct())
    assert e.kill.active and "3회 연속" in e.kill.reason()
    e.conn.close()


async def test_successful_submit_resets_error_count(tmp_path):
    env = Env(tmp_path)
    env.oms.max_consecutive_errors = 2
    env.oms.consecutive_errors = 1
    o = await env.oms.submit(buy(), env.acct())
    assert o.status in ("PENDING", "FILLED") and env.oms.consecutive_errors == 0
    env.conn.close()
