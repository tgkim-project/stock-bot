"""호가 단위와 지정가 계산 (실거래 주문용).

토스는 국내 지정가가 호가 단위에 맞지 않으면 400 invalid-request 로 거부하고,
미국은 $1 이상 소수 둘째 자리, $1 미만 넷째 자리까지 받는다.

국내 호가 단위 (KOSPI·KOSDAQ 통합, 2023-01-25~):
    ~2,000 미만 1 / ~5,000 미만 5 / ~20,000 미만 10 / ~50,000 미만 50
    ~200,000 미만 100 / ~500,000 미만 500 / 그 이상 1,000
ETF·ETN 등은 단위가 다를 수 있다 — 틀리면 토스가 거부하므로 주문이 나가지 않는다 (안전한 쪽).
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from stockbot.domain import Side

_KR_TICKS: list[tuple[Decimal, Decimal]] = [
    (Decimal(2_000), Decimal(1)),
    (Decimal(5_000), Decimal(5)),
    (Decimal(20_000), Decimal(10)),
    (Decimal(50_000), Decimal(50)),
    (Decimal(200_000), Decimal(100)),
    (Decimal(500_000), Decimal(500)),
]
_KR_TOP_TICK = Decimal(1_000)


def kr_tick(price: Decimal) -> Decimal:
    for upper, tick in _KR_TICKS:
        if price < upper:
            return tick
    return _KR_TOP_TICK


def us_tick(price: Decimal) -> Decimal:
    return Decimal("0.01") if price >= 1 else Decimal("0.0001")


def tick_size(price: Decimal, currency: str) -> Decimal:
    return kr_tick(price) if currency == "KRW" else us_tick(price)


def round_to_tick(price: Decimal, currency: str, *, up: bool) -> Decimal:
    """호가 단위에 맞춘다. up=True 면 올림, False 면 내림."""
    if price <= 0:
        raise ValueError(f"가격은 양수여야 합니다: {price}")
    rounding = ROUND_CEILING if up else ROUND_FLOOR
    tick = tick_size(price, currency)
    out = (price / tick).to_integral_value(rounding=rounding) * tick
    # 단위 경계를 넘으면 새 구간 단위로 다시 맞춘다 (예: 1,999.5 올림 → 2,000)
    tick2 = tick_size(out, currency)
    if tick2 != tick:
        out = (out / tick2).to_integral_value(rounding=rounding) * tick2
    return out.quantize(tick2 if tick2 < 1 else Decimal(1))


def is_on_tick(price: Decimal, currency: str) -> bool:
    return price > 0 and price % tick_size(price, currency) == 0


def marketable_limit(
    side: Side,
    ref_price: Decimal,
    currency: str,
    *,
    slippage_bps: Decimal,
    lower_limit: Decimal | None = None,
    upper_limit: Decimal | None = None,
) -> Decimal:
    """즉시 체결을 노리되 상한이 있는 지정가 (시장가 대신).

    매수는 현재가 + 슬리피지에서 올림, 매도는 현재가 - 슬리피지에서 내림. 가격제한폭(상·하한가) 안으로 자른다.
    """
    if ref_price <= 0:
        raise ValueError(f"기준가는 양수여야 합니다: {ref_price}")
    if slippage_bps < 0:
        raise ValueError("슬리피지는 0 이상이어야 합니다")
    k = slippage_bps / Decimal(10_000)
    if side == "BUY":
        price = round_to_tick(ref_price * (1 + k), currency, up=True)
        if upper_limit is not None and price > upper_limit:
            price = upper_limit
    else:
        price = round_to_tick(ref_price * (1 - k), currency, up=False)
        if lower_limit is not None and price < lower_limit:
            price = lower_limit
    return price
