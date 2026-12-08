"""당일 청산(intraday): 시간 구간, 설정 읽기, 리스크 예외, 정규장 시각, 백테스트 규칙."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from stockbot.backtest import BacktestEngine
from stockbot.clock import KST
from stockbot.config import RiskConfig
from stockbot.data.bars import Bar, parse_timeframe
from stockbot.domain import OrderRequest, Signal
from stockbot.execution import CostModel
from stockbot.market import regular_hours
from stockbot.risk import SessionHours
from stockbot.strategy import IntradaySpec, Strategy, StrategyError, load_strategy

from tests.unit.test_risk import acct, check, manager

D = Decimal
CLOSE = datetime(2026, 12, 8, 15, 30, tzinfo=KST)


def test_phase_windows():
    spec = IntradaySpec(flatten=True)  # 기본: 마감 30분 전 매수 금지, 20분 전 청산
    assert spec.phase(CLOSE - timedelta(minutes=31), CLOSE) == "normal"
    assert spec.phase(CLOSE - timedelta(minutes=30), CLOSE) == "no_entry"
    assert spec.phase(CLOSE - timedelta(minutes=21), CLOSE) == "no_entry"
    assert spec.phase(CLOSE - timedelta(minutes=20), CLOSE) == "flatten"
    assert spec.phase(CLOSE + timedelta(minutes=5), CLOSE) == "flatten"
    assert spec.phase(CLOSE - timedelta(minutes=5), None) == "normal"  # 휴장
    assert IntradaySpec().phase(CLOSE - timedelta(minutes=5), CLOSE) == "normal"  # 꺼져 있으면 항상 normal


def test_spec_validation():
    with pytest.raises(ValidationError):
        IntradaySpec(flatten_minutes=0)
    with pytest.raises(ValidationError):
        IntradaySpec(flaten=True)  # 오타는 거부


def test_loader_reads_intraday(tmp_path: Path):
    p = tmp_path / "s.yaml"
    p.write_text(
        "name: t\nstrategy: sma_cross\ntimeframe: 5m\nsymbols: ['005930']\n"
        "intraday: {flatten: true, flatten_minutes: 15}\n", "utf-8",
    )
    s = load_strategy(p)
    assert s.intraday.flatten and s.intraday.flatten_minutes == 15 and s.intraday.entry_cutoff_minutes == 30
    p.write_text("name: t\nstrategy: sma_cross\nsymbols: ['005930']\n", "utf-8")
    assert not load_strategy(p).intraday.flatten  # 기본은 꺼짐
    p.write_text("name: t\nstrategy: sma_cross\nsymbols: ['005930']\nintraday: {flaten: true}\n", "utf-8")
    with pytest.raises(StrategyError):
        load_strategy(p)


def test_liquidation_must_be_sell():
    with pytest.raises(ValueError):
        OrderRequest("005930", "BUY", D(1), liquidation=True)


async def test_liquidation_sell_exempt_from_daily_order_count(tmp_path):
    rm = manager(tmp_path, RiskConfig(max_orders_per_day=1))
    rm.record(datetime(2026, 12, 8, 9, 30, tzinfo=KST))
    a = acct(positions={"005930": D(5)})
    assert "일 주문" in (await check(rm, OrderRequest("005930", "SELL", D(5)), a)).reason
    assert (await check(rm, OrderRequest("005930", "SELL", D(5), liquidation=True), a)).ok
    rm.kill.trip("수동")
    assert "킬스위치" in (await check(rm, OrderRequest("005930", "SELL", D(5), liquidation=True), a)).reason


async def test_regular_hours_and_close():
    o, c = regular_hours("005930", date(2026, 12, 8))
    assert (o.astimezone(KST).hour, c.astimezone(KST).hour, c.astimezone(KST).minute) == (9, 15, 30)
    s = SessionHours(None)
    close = await s.regular_close("005930", datetime(2026, 12, 8, 10, 0, tzinfo=KST))
    assert close == datetime(2026, 12, 8, 15, 30, tzinfo=KST)
    # 미국: 뉴욕 16:00 (12-07 월) = 한국 12-08 06:00
    close = await s.regular_close("AAPL", datetime(2026, 12, 8, 0, 30, tzinfo=KST))
    assert close == datetime(2026, 12, 8, 6, 0, tzinfo=KST)
    assert await s.regular_close("AAPL", datetime(2026, 12, 13, 0, 30, tzinfo=KST)) is None  # 뉴욕 토요일


# ── 백테스트 ───────────────────────────────────────────
class AlwaysLong(Strategy):
    """매 봉 '보유 아니면 매수' 신호."""

    key = "always_long"

    def __init__(self):
        super().__init__("al", ["005930"], parse_timeframe("5m"))

    def on_bar(self, bar, ctx):
        if ctx.position(bar.symbol).quantity == 0:
            return [Signal(bar.symbol, target_weight=D("0.5"), reason="매수")]
        return []


def intraday_bars(days=2):
    out = []
    for d in range(days):
        t = datetime(2026, 12, 7 + d, 9, 0, tzinfo=KST)
        while t < datetime(2026, 12, 7 + d, 15, 30, tzinfo=KST):
            out.append(Bar("005930", t, D(100), D(100), D(100), D(100), D(1000), "KRW"))
            t += timedelta(minutes=5)
    return {"005930": out}


def run_bt(flatten):
    s = AlwaysLong()
    s.intraday = IntradaySpec(flatten=flatten)
    return BacktestEngine(s, intraday_bars(), cash=D(1_000_000), costs=CostModel(D(0), D(0), D(0))).run()


def test_backtest_without_flatten_holds_overnight():
    r = run_bt(False)
    assert [f.side for f in r.fills] == ["BUY"]


def test_backtest_flatten_sells_before_close_every_day():
    r = run_bt(True)
    fills = [(f.side, f.ts.astimezone(KST)) for f in r.fills]
    assert [s for s, _ in fills] == ["BUY", "SELL", "BUY", "SELL"]
    sells = [t for s, t in fills if s == "SELL"]
    # 15:10 봉에서 청산 결정 → 다음 봉(15:15) 시가 체결, 이후 마감까지 새 매수 없음
    assert [t.strftime("%m-%d %H:%M") for t in sells] == ["12-07 15:15", "12-08 15:15"]
    buys = [t for s, t in fills if s == "BUY"]
    assert all(t.time() < datetime(2026, 1, 1, 15, 0).time() for t in buys)
    assert any("신규 매수 금지" in sk.reason for sk in r.skipped)
    assert r.final_equity == D(1_000_000)
