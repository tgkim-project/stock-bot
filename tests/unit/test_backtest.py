"""백테스트 엔진·지표·전략 로더."""

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from stockbot.backtest import BacktestEngine, BacktestError, compute_metrics
from stockbot.backtest.metrics import daily_returns, max_drawdown, sharpe_ratio
from stockbot.clock import KST
from stockbot.data.bars import Bar, parse_timeframe
from stockbot.domain import Signal
from stockbot.execution import CostModel
from stockbot.strategy import Strategy, StrategyError, load_strategy
from stockbot.strategy.sma_cross import SmaCross

D = Decimal
DAY0 = datetime(2026, 1, 5, tzinfo=KST)
NO_COST = CostModel(D(0), D(0), D(0))
DAILY = parse_timeframe("1d")


def bars(symbol, closes, opens=None, currency="KRW"):
    opens = opens or closes
    return [
        Bar(symbol, DAY0 + timedelta(days=i), D(o), D(max(o, c)), D(min(o, c)), D(c), D(1000), currency)
        for i, (o, c) in enumerate(zip(opens, closes))
    ]


class Scripted(Strategy):
    """bar 인덱스별로 정해 둔 신호를 낸다. 본 히스토리를 기록한다."""

    key = "scripted"

    def __init__(self, symbols, script, **kw):
        super().__init__("test", symbols, DAILY)
        self.script = script  # {(symbol, i): Signal}
        self.seen: list[tuple[str, int, datetime]] = []
        self.fills = []
        self.i = {s: -1 for s in symbols}

    def on_bar(self, bar, ctx):
        self.i[bar.symbol] += 1
        hist = ctx.history(bar.symbol, 1000)
        self.seen.append((bar.symbol, len(hist), hist[-1].ts))
        sig = self.script.get((bar.symbol, self.i[bar.symbol]))
        return [sig] if sig else []

    def on_fill(self, fill, ctx):
        self.fills.append(fill)


def run(strategy, data, cash=1_000_000, costs=NO_COST, **kw):
    return BacktestEngine(strategy, data, cash=D(cash), costs=costs, **kw).run()


def test_signal_fills_at_next_bar_open_no_lookahead():
    data = {"A": bars("A", closes=[100, 110, 120, 130], opens=[100, 105, 115, 125])}
    s = Scripted(["A"], {("A", 0): Signal("A", target_qty=D(10))})
    r = run(s, data)
    assert len(r.fills) == 1
    f = r.fills[0]
    assert f.ts == DAY0 + timedelta(days=1)  # 신호 다음 봉
    assert f.price == D(105)  # 다음 봉 시가
    # 전략은 매번 현재 봉까지만 봤다
    for i, (_, n, last_ts) in enumerate(s.seen):
        assert n == i + 1 and last_ts == DAY0 + timedelta(days=i)
    assert s.fills == r.fills
    assert r.final_equity == D(1_000_000) - D(1050) + D(1300)


def test_costs_and_slippage_applied():
    data = {"A": bars("A", [100, 100, 100, 100])}
    costs = CostModel(commission_rate=D("0.01"), sell_tax_rate=D("0.01"), slippage_bps=D(100))
    s = Scripted(["A"], {("A", 0): Signal("A", target_qty=D(10)), ("A", 1): Signal("A", target_qty=D(0))})
    r = run(s, data, costs=costs)
    buy, sell = r.fills
    assert buy.price == D(101) and buy.commission == D("10.10")
    assert sell.price == D(99) and sell.tax == D("9.90")
    assert r.final_equity < D(1_000_000)
    assert r.total_fees == buy.fees + sell.fees


def test_buy_capped_by_cash_and_skipped_when_broke():
    data = {"A": bars("A", [100, 100, 100])}
    s = Scripted(["A"], {("A", 0): Signal("A", target_qty=D(50)), ("A", 1): Signal("A", target_qty=D(100))})
    r = run(s, data, cash=1000)
    assert r.fills[0].quantity == D(10)
    assert [x.reason for x in r.skipped] == ["현금 부족"]


def test_sells_execute_before_buys_on_same_bar():
    data = {"A": bars("A", [100, 100, 100]), "B": bars("B", [100, 100, 100])}
    s = Scripted(
        ["A", "B"],
        {
            ("A", 0): Signal("A", target_qty=D(10)),
            ("A", 1): Signal("A", target_qty=D(0)),
            ("B", 1): Signal("B", target_qty=D(10)),
        },
    )
    r = run(s, data, cash=1000)  # 현금은 한 종목 몫뿐
    assert [(f.side, f.symbol) for f in r.fills] == [("BUY", "A"), ("SELL", "A"), ("BUY", "B")]


def test_limit_order_fills_only_when_touched():
    data = {"A": bars("A", closes=[100, 100, 90], opens=[100, 100, 100])}
    s = Scripted(
        ["A"],
        {
            ("A", 0): Signal("A", target_qty=D(1), order_type="LIMIT", limit_price=D(95)),  # 봉1 저가 100 → 미체결
            ("A", 1): Signal("A", target_qty=D(1), order_type="LIMIT", limit_price=D(95)),  # 봉2 저가 90 → 95 체결
        },
    )
    r = run(s, data)
    assert [x.reason for x in r.skipped] == ["지정가 미도달"]
    assert r.fills[0].price == D(95)


def test_start_date_uses_earlier_bars_as_warmup_only():
    data = {"A": bars("A", [100] * 6)}
    s = Scripted(["A"], {})
    r = run(s, data, start=DAY0 + timedelta(days=3))
    assert len(r.equity_curve) == 3
    assert s.seen[0][1] == 4  # 시작일에 이미 이전 3봉 + 현재 봉을 볼 수 있다


def test_end_cuts_timeline_and_benchmark():
    data = {"A": bars("A", [100, 110, 120, 130])}
    r = run(Scripted(["A"], {}), data, end=DAY0 + timedelta(days=1))
    assert len(r.equity_curve) == 2
    assert r.benchmark["A"] == (D(100), D(110))


def test_engine_validation():
    with pytest.raises(BacktestError):
        BacktestEngine(Scripted(["A"], {}), {}, cash=D(1), costs=NO_COST)
    mixed = {"A": bars("A", [1]), "B": bars("B", [1], currency="USD")}
    with pytest.raises(BacktestError):
        BacktestEngine(Scripted(["A", "B"], {}), mixed, cash=D(1), costs=NO_COST)


# ── 지표 ───────────────────────────────────────────────
def test_max_drawdown():
    assert max_drawdown([D(100), D(120), D(90), D(130), D(117)]) == D(90) / D(120) - 1
    assert max_drawdown([D(1), D(2), D(3)]) == 0


def test_daily_returns_and_sharpe():
    pts = [(DAY0, D(100)), (DAY0 + timedelta(hours=1), D(101)), (DAY0 + timedelta(days=1), D(110))]
    rets = daily_returns(pts)
    assert rets == pytest.approx([110 / 101 - 1])
    assert sharpe_ratio([0.01, 0.01]) is None  # 변동 0
    assert sharpe_ratio([0.01, 0.03]) > 0


def test_compute_metrics():
    data = {"A": bars("A", [100, 100, 120, 120])}
    s = Scripted(["A"], {("A", 0): Signal("A", target_qty=D(10)), ("A", 2): Signal("A", target_qty=D(0))})
    m = compute_metrics(run(s, data, cash=10_000))
    assert m.total_return == D(200) / D(10_000)
    assert m.n_fills == 2 and m.n_sells == 1 and m.win_rate == 1.0
    assert m.realized_pnl == D(200)
    assert m.exposure == 0.5  # 4개 시점 중 2개 보유
    assert m.cagr is None  # 기간이 너무 짧다


# ── 예제 전략 / 로더 ───────────────────────────────────
def test_sma_cross_buys_on_golden_and_sells_on_dead_cross():
    closes = [10] * 5 + [20] * 5 + [5] * 5
    s = SmaCross("sma", ["A"], DAILY, {"fast": 2, "slow": 4, "weight": "0.5"})
    r = run(s, {"A": bars("A", closes)}, cash=1000)
    assert [f.side for f in r.fills] == ["BUY", "SELL"]
    assert r.fills[0].ts == DAY0 + timedelta(days=6)  # 교차 봉(5) 다음 봉
    assert s.warmup == 5


def test_sma_params_validated():
    with pytest.raises(StrategyError):
        SmaCross("x", ["A"], DAILY, {"fast": 20, "slow": 5})
    with pytest.raises(StrategyError):
        SmaCross("x", ["A"], DAILY, {"unknown": 1})


def test_loader(tmp_path: Path):
    p = tmp_path / "s.yaml"
    p.write_text('name: t1\nstrategy: sma_cross\ntimeframe: 5m\nsymbols: ["005930", aapl]\nparams: {fast: 3}\n', "utf-8")
    s = load_strategy(p)
    assert isinstance(s, SmaCross)
    assert s.symbols == ["005930", "AAPL"]
    assert s.timeframe.minutes == 5
    assert s.params.fast == 3


@pytest.mark.parametrize(
    "body, msg",
    [
        ("name: t\nstrategy: sma_cross\nsymbols: [000660]\n", "따옴표"),  # YAML 8진수 함정
        ("name: t\nstrategy: nope\nsymbols: ['A']\n", "알 수 없는 전략"),
        ("name: 'bad-name'\nstrategy: sma_cross\nsymbols: ['A']\n", "name"),
        ("name: t\nstrategy: sma_cross\ntimeframe: 7m\nsymbols: ['A']\n", "지원하지 않는 주기"),
        ("name: t\nstrategy: sma_cross\nsymbols: ['A', 'A']\n", "중복"),
        ("name: t\nstrategy: 'os:path'\nsymbols: ['A']\n", "Strategy 하위 클래스"),
        ("- a\n", "매핑"),
    ],
)
def test_loader_errors(tmp_path: Path, body, msg):
    p = tmp_path / "s.yaml"
    p.write_text(body, "utf-8")
    with pytest.raises(StrategyError, match=msg):
        load_strategy(p)


def test_loader_module_class_reference(tmp_path: Path):
    p = tmp_path / "s.yaml"
    p.write_text("name: t\nstrategy: 'stockbot.strategy.sma_cross:SmaCross'\nsymbols: ['A']\n", "utf-8")
    assert isinstance(load_strategy(p), SmaCross)
