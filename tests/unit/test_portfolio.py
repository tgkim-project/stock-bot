from datetime import datetime
from decimal import Decimal

import pytest

from stockbot.clock import KST
from stockbot.domain import Fill, OrderRequest, Signal
from stockbot.execution import CostModel, order_for_signal, target_quantity
from stockbot.portfolio import Portfolio, PortfolioError

D = Decimal
T = datetime(2026, 12, 7, 9, 0, tzinfo=KST)


def fill(side, qty, price, commission="0", tax="0", symbol="005930"):
    return Fill(symbol, side, D(qty), D(price), T, D(commission), D(tax))


# ── domain ─────────────────────────────────────────────
def test_signal_validation():
    Signal("A", target_weight=D("0.5"))
    Signal("A", target_qty=D(3))
    for kwargs in (
        {},
        {"target_weight": D("0.1"), "target_qty": D(1)},
        {"target_weight": D("1.1")},
        {"target_weight": D("-0.1")},
        {"target_qty": D(-1)},
        {"target_qty": D(1), "order_type": "LIMIT"},
        {"target_qty": D(1), "limit_price": D(100)},
    ):
        with pytest.raises(ValueError):
            Signal("A", **kwargs)


def test_order_request_validation():
    with pytest.raises(ValueError):
        OrderRequest("A", "BUY", D(0))
    with pytest.raises(ValueError):
        OrderRequest("A", "BUY", D(1), order_type="LIMIT")


# ── portfolio ──────────────────────────────────────────
def test_buy_then_sell_realized_pnl_includes_all_fees():
    p = Portfolio(D(1_000_000))
    p.apply_fill(fill("BUY", 10, 1000, commission="10"))
    p.apply_fill(fill("BUY", 10, 2000, commission="20"))
    assert p.position_qty("005930") == 20
    assert p.position("005930").avg_price == D(1500)
    assert p.cash == D(1_000_000) - D(30_000) - D(30)

    pnl = p.apply_fill(fill("SELL", 5, 1800, commission="9", tax="18"))
    # (1800-1500)*5 - 27 - 매수수수료 30*(5/20)=7.5
    assert pnl == D("1465.5")
    assert p.realized_pnl == D("1465.5")
    assert p.total_fees == D(30) + D(27)
    assert p.position_qty("005930") == 15

    p.apply_fill(fill("SELL", 15, 1500))
    assert "005930" not in p.positions
    # 전부 정리하면 현금 = 초기 + 실현손익
    assert p.cash == D(1_000_000) + p.realized_pnl


def test_equity_uses_prices_and_falls_back_to_avg_price():
    p = Portfolio(D(10_000))
    p.apply_fill(fill("BUY", 2, 1000))
    assert p.equity({"005930": D(1500)}) == D(8000) + D(3000)
    assert p.equity({}) == D(10_000)


def test_rejects_overdraft_and_short():
    p = Portfolio(D(1000))
    with pytest.raises(PortfolioError):
        p.apply_fill(fill("BUY", 2, 1000))
    with pytest.raises(PortfolioError):
        p.apply_fill(fill("SELL", 1, 100))
    with pytest.raises(PortfolioError):
        Portfolio(D(-1))


# ── costs / sizing ─────────────────────────────────────
def test_cost_model():
    c = CostModel(commission_rate=D("0.001"), sell_tax_rate=D("0.002"), slippage_bps=D(10))
    assert c.fill_price("BUY", D(1000)) == D(1001)
    assert c.fill_price("SELL", D(1000)) == D(999)
    assert c.commission(D(10000)) == D(10)
    assert c.tax("SELL", D(10000)) == D(20)
    assert c.tax("BUY", D(10000)) == 0
    with pytest.raises(ValueError):
        CostModel(commission_rate=D(-1))


def test_target_quantity_floors():
    s = Signal("A", target_weight=D("0.1"))
    assert target_quantity(s, equity=D(1_000_000), price=D(30_000)) == 3  # 3.33 → 3
    assert target_quantity(Signal("A", target_qty=D("2.7")), equity=D(0), price=D(1)) == 2
    with pytest.raises(ValueError):
        target_quantity(s, equity=D(1), price=D(0))


def test_order_for_signal_delta():
    sig = Signal("A", target_weight=D("0.5"), reason="r")
    o = order_for_signal(sig, equity=D(10_000), price=D(100), current_qty=D(20))
    assert (o.side, o.quantity, o.reason) == ("BUY", D(30), "r")
    o = order_for_signal(sig, equity=D(10_000), price=D(100), current_qty=D(80))
    assert (o.side, o.quantity) == ("SELL", D(30))
    assert order_for_signal(sig, equity=D(10_000), price=D(100), current_qty=D(50)) is None


def test_exit_sells_fractional_holding_entirely():
    o = order_for_signal(Signal("AAPL", target_weight=D(0)), equity=D(1), price=D(1), current_qty=D("1.25"))
    assert (o.side, o.quantity) == ("SELL", D("1.25"))
    # 일부 매도는 정수 주
    o = order_for_signal(Signal("AAPL", target_qty=D(1)), equity=D(1), price=D(1), current_qty=D("2.5"))
    assert o.quantity == D(1)
