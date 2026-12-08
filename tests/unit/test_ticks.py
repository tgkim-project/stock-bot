from decimal import Decimal as D

import pytest

from stockbot.execution.ticks import is_on_tick, kr_tick, marketable_limit, round_to_tick, us_tick


@pytest.mark.parametrize(
    ("price", "tick"),
    [(1_999, 1), (2_000, 5), (4_995, 5), (5_000, 10), (19_990, 10), (20_000, 50), (49_950, 50),
     (50_000, 100), (199_900, 100), (200_000, 500), (499_500, 500), (500_000, 1_000), (1_234_000, 1_000)],
)
def test_kr_tick_table(price, tick):
    assert kr_tick(D(price)) == D(tick)


def test_us_tick():
    assert us_tick(D("1")) == D("0.01") and us_tick(D("0.99")) == D("0.0001")


def test_round_to_tick_kr():
    assert round_to_tick(D("70130"), "KRW", up=True) == D(70200)
    assert round_to_tick(D("70130"), "KRW", up=False) == D(70100)
    assert round_to_tick(D("70100"), "KRW", up=True) == D(70100)
    # 구간 경계를 넘으면 새 단위로: 49,990 올림 → 50,000 (50 단위) → 100 단위로도 50,000
    assert round_to_tick(D("49990"), "KRW", up=True) == D(50000)
    assert round_to_tick(D("1999.5"), "KRW", up=True) == D(2000)
    assert is_on_tick(D(70100), "KRW") and not is_on_tick(D(70150), "KRW")


def test_round_to_tick_us():
    assert round_to_tick(D("110.333"), "USD", up=True) == D("110.34")
    assert round_to_tick(D("110.339"), "USD", up=False) == D("110.33")
    assert round_to_tick(D("0.12345"), "USD", up=False) == D("0.1234")
    assert str(round_to_tick(D("110"), "USD", up=True)) == "110.00"


def test_round_to_tick_rejects_non_positive():
    with pytest.raises(ValueError):
        round_to_tick(D(0), "KRW", up=True)


def test_marketable_limit_buy_sell_and_price_band():
    # 매수: 70,000 * 1.003 = 70,210 → 올림 70,300
    assert marketable_limit("BUY", D(70_000), "KRW", slippage_bps=D(30)) == D(70_300)
    # 매도: 70,000 * 0.997 = 69,790 → 내림 69,700
    assert marketable_limit("SELL", D(70_000), "KRW", slippage_bps=D(30)) == D(69_700)
    # 상한가 근처: 상한가로 자른다
    assert marketable_limit("BUY", D(70_000), "KRW", slippage_bps=D(30), upper_limit=D(70_100)) == D(70_100)
    assert marketable_limit("SELL", D(70_000), "KRW", slippage_bps=D(30), lower_limit=D(69_900)) == D(69_900)
    assert marketable_limit("BUY", D("110"), "USD", slippage_bps=D(30)) == D("110.33")
    with pytest.raises(ValueError):
        marketable_limit("BUY", D(0), "KRW", slippage_bps=D(30))
