"""Signal(목표 비중/수량) → OrderRequest(사고팔 수량).

- 수량은 정수 주 단위로 내림 (토스 소수점 주문은 미국 주식 매도만 가능하므로 매수는 정수만).
- 목표 0 이면 보유 수량 전부를 판다 (기존 소수점 보유분 포함).
- 현금 한도 체크는 여기서 하지 않는다 (엔진/리스크 몫).
"""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal

from stockbot.domain import ZERO, OrderRequest, Signal


def floor_qty(x: Decimal) -> Decimal:
    return x.to_integral_value(rounding=ROUND_FLOOR)


def target_quantity(signal: Signal, *, equity: Decimal, price: Decimal) -> Decimal:
    if signal.target_qty is not None:
        return floor_qty(signal.target_qty)
    assert signal.target_weight is not None
    if signal.target_weight == 0:
        return ZERO
    if price <= 0:
        raise ValueError(f"가격이 0 이하라 비중을 수량으로 바꿀 수 없습니다: {signal.symbol} {price}")
    return max(ZERO, floor_qty(equity * signal.target_weight / price))


def order_for_signal(
    signal: Signal, *, equity: Decimal, price: Decimal, current_qty: Decimal
) -> OrderRequest | None:
    """목표와 현재 보유의 차이만큼 주문. 차이가 없으면 None."""
    target = target_quantity(signal, equity=equity, price=price)
    delta = target - current_qty
    if target > 0 and delta < 0:
        # 일부 매도는 정수 주 단위로 (소수점 보유분은 목표 0 일 때만 정리)
        delta = -floor_qty(-delta)
    if delta == 0:
        return None
    side = "BUY" if delta > 0 else "SELL"
    return OrderRequest(
        symbol=signal.symbol,
        side=side,
        quantity=abs(delta),
        order_type=signal.order_type,
        limit_price=signal.limit_price,
        reason=signal.reason,
    )
