"""리스크 규칙, 킬스위치, 종목 상태, 장 시간, 시장 구분."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from stockbot.clock import KST
from stockbot.config import RiskConfig
from stockbot.domain import OrderRequest
from stockbot.market import bar_is_final, currency_of, market_of, us_regular_open
from stockbot.risk import AccountSnapshot, KillSwitch, RiskManager, SessionHours, SymbolGuard
from stockbot.risk.guard import _matches
from stockbot.toss.errors import TossServerError
from stockbot.toss.models import StockInfo, StockWarning

D = Decimal
NOW = datetime(2026, 12, 8, 10, 0, tzinfo=KST)


class Session:
    def __init__(self, open_=True):
        self.open = open_

    async def is_open(self, symbol, now):
        return self.open


class Guard:
    def __init__(self, reason=None):
        self.reason = reason

    def blocked_reason(self, symbol):
        return self.reason


def manager(tmp_path, cfg=None, guard=None, session=None, currency="KRW"):
    return RiskManager(
        cfg or RiskConfig(), KillSwitch(tmp_path / "KILL"), guard or Guard(), session or Session(),
        ["005930", "000660"], currency,
    )


def acct(equity=D(10_000_000), positions=None, prices=None, day_start=None, open_buys=D(0), now=NOW):
    return AccountSnapshot(
        now=now, equity=equity, cash=equity, positions=positions or {},
        prices=prices or {"005930": D(100_000), "000660": D(100_000)},
        day_start_equity=day_start, open_buy_value=open_buys,
    )


async def check(rm, req, a=None):
    return await rm.check(req, a or acct())


def buy(qty, symbol="005930", **kw):
    return OrderRequest(symbol, "BUY", D(qty), **kw)


async def test_ok_buy_within_limits(tmp_path):
    d = await check(manager(tmp_path), buy(10))  # 100만 = 10%
    assert d.ok, d.reason


@pytest.mark.parametrize(
    "req, a, fragment",
    [
        (buy(11), None, "매수 1건"),
        (buy(1, symbol="035720"), None, "허용 목록"),
        (buy(5), acct(positions={"005930": D(16)}), "종목 비중"),
        (buy(10), acct(positions={"000660": D(19)}, open_buys=D(7_000_000)), "총 투자 비중"),
        (buy(1), acct(equity=D(9_700_000), day_start=D(10_000_000)), "당일 손실"),
        (buy(1, symbol="000660"), acct(prices={"005930": D(1)}), "현재가"),
        (buy(1, order_type="LIMIT", limit_price=D(120_000)), None, "지정가"),
        (buy(1), acct(equity=D(0)), "평가자산"),
    ],
)
async def test_buy_rules(tmp_path, req, a, fragment):
    d = await check(manager(tmp_path), req, a)
    assert not d.ok and fragment in d.reason, d.reason


async def test_sells_skip_size_and_loss_rules(tmp_path):
    rm = manager(tmp_path)
    sell = OrderRequest("005930", "SELL", D(50))
    assert (await check(rm, sell, acct(equity=D(5_000_000), day_start=D(10_000_000)))).ok


async def test_max_order_value_applies_to_sells(tmp_path):
    rm = manager(tmp_path, RiskConfig(max_order_value={"KRW": D(1_000_000)}))
    d = await check(rm, OrderRequest("005930", "SELL", D(11)))
    assert not d.ok and "한도" in d.reason


async def test_blockers_in_order(tmp_path):
    rm = manager(tmp_path, session=Session(False))
    assert "장 운영" in (await check(rm, buy(1))).reason
    rm = manager(tmp_path, guard=Guard("거래정지"))
    assert (await check(rm, buy(1))).reason == "거래정지"
    rm = manager(tmp_path)
    rm.kill.trip("수동")
    assert "킬스위치" in (await check(rm, buy(1))).reason


async def test_order_rate_limits(tmp_path):
    rm = manager(tmp_path, RiskConfig(max_orders_per_minute=2, max_orders_per_day=3))
    rm.record(NOW)
    rm.record(NOW + timedelta(seconds=10))
    assert "분당" in (await check(rm, buy(1), acct(now=NOW + timedelta(seconds=30)))).reason
    assert (await check(rm, buy(1), acct(now=NOW + timedelta(seconds=61)))).ok
    rm.record(NOW + timedelta(seconds=61))
    assert "일 주문" in (await check(rm, buy(1), acct(now=NOW + timedelta(minutes=5)))).reason
    assert (await check(rm, buy(1), acct(now=NOW + timedelta(days=1)))).ok  # 다음 날 초기화


def test_kill_switch_file(tmp_path):
    k = KillSwitch(tmp_path / "d" / "KILL", clock=lambda: NOW)
    assert not k.active
    k.trip("이유1")
    k.trip("이유2")
    assert k.active and k.reason().endswith("이유2")
    (tmp_path / "d" / "KILL").write_text("", encoding="utf-8")
    assert "수동" in k.reason()


def test_warning_patterns():
    assert _matches("VI_STATIC", ["VI_*"])
    assert _matches("OVERHEATED", ["OVERHEATED"])
    assert not _matches("OVERHEATED_X", ["OVERHEATED"])


def _info(symbol, status="ACTIVE", suspended=False):
    detail = None
    if symbol[0].isdigit() or suspended:
        detail = {"liquidationTrading": False, "nxtSupported": True, "krxTradingSuspended": suspended}
    return StockInfo.model_validate({
        "symbol": symbol, "name": symbol, "englishName": symbol, "isinCode": "X", "market": "KOSPI",
        "securityType": "STOCK", "isCommonShare": True, "status": status, "currency": "KRW",
        "sharesOutstanding": "1", "koreanMarketDetail": detail,
    })


class FakeRest:
    def __init__(self, infos, warnings, fail_stocks=False, fail_warn=()):
        self.infos, self.warnings, self.fail_stocks, self.fail_warn = infos, warnings, fail_stocks, fail_warn

    async def stocks(self, symbols):
        if self.fail_stocks:
            raise TossServerError("x", status=500)
        return [i for i in self.infos if i.symbol in symbols]

    async def stock_warnings(self, symbol):
        if symbol in self.fail_warn:
            raise TossServerError("x", status=500)
        return [StockWarning(warning_type=w) for w in self.warnings.get(symbol, [])]


async def test_symbol_guard():
    rest = FakeRest(
        [_info("A1"), _info("B2", suspended=True), _info("C3", status="DELISTED"), _info("D4"), _info("E5")],
        {"A1": ["VI_DYNAMIC"], "D4": ["SOMETHING_ELSE"]},
        fail_warn=("E5",),
    )
    g = SymbolGuard(rest, ["VI_*"], clock=lambda: NOW)
    assert g.blocked_reason("A1") == "종목 상태 미확인"
    await g.refresh(["A1", "B2", "C3", "D4", "E5", "F6"])
    assert "VI_DYNAMIC" in g.blocked_reason("A1")
    assert g.blocked_reason("B2") == "거래정지"
    assert "DELISTED" in g.blocked_reason("C3")
    assert g.blocked_reason("D4") is None
    assert g.blocked_reason("E5") == "종목 상태 확인 실패"
    assert g.blocked_reason("F6") == "종목 정보 없음"

    g2 = SymbolGuard(FakeRest([], {}, fail_stocks=True), [], clock=lambda: NOW)
    await g2.refresh(["A1"])
    assert g2.blocked_reason("A1") == "종목 상태 확인 실패"


async def test_session_hours_us_and_kr_without_calendar():
    s = SessionHours(None)
    ny_open = datetime(2026, 12, 8, 0, 30, tzinfo=KST)  # 뉴욕 12-07(월) 10:30
    assert await s.is_open("AAPL", ny_open)
    assert not await s.is_open("AAPL", ny_open + timedelta(hours=6))  # 16:30
    assert not await s.is_open("005930", NOW)  # 캘린더 없으면 국내는 닫힘으로


def test_market_helpers():
    assert market_of("005930") == "kr" and market_of("0101N0") == "kr" and market_of("BRK.B") == "us"
    assert currency_of("AAPL") == "USD"
    with pytest.raises(ValueError):
        market_of("")
    with pytest.raises(ValueError):
        us_regular_open(datetime(2026, 12, 8, 0, 0))
    assert us_regular_open(datetime(2026, 12, 12, 0, 30, tzinfo=KST))  # 뉴욕 금 10:30
    assert not us_regular_open(datetime(2026, 12, 13, 0, 30, tzinfo=KST))  # 뉴욕 토 10:30


def test_us_daily_bar_not_final_during_us_session():
    """M2 버그 회귀: 미국 일봉은 뉴욕 날짜로 판단해야 한다."""
    bar_ts = datetime(2026, 12, 7, 14, 0, tzinfo=KST)  # 뉴욕 12-07 자정
    during = datetime(2026, 12, 8, 1, 0, tzinfo=KST)  # 뉴욕 12-07 11:00 (장중)
    after = datetime(2026, 12, 8, 14, 30, tzinfo=KST)  # 뉴욕 12-08 00:30
    assert not bar_is_final("AAPL", "1d", bar_ts, during)
    assert bar_is_final("AAPL", "1d", bar_ts, after)
    kr_bar = datetime(2026, 12, 7, 0, 0, tzinfo=KST)
    assert bar_is_final("005930", "1d", kr_bar, during)
    assert bar_is_final("005930", "1m", kr_bar, kr_bar) and not bar_is_final("005930", "1m", during, kr_bar)
