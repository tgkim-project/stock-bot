"""단일 통화 포트폴리오 (현금 + 포지션). 백테스트와 페이퍼 브로커가 같이 쓴다.

- 금액은 전부 Decimal.
- 공매도 없음: 보유 수량보다 많이 팔면 예외.
- 실현손익 = (매도가 - 평균단가) × 수량 - 매도 비용 - 그 수량에 해당하는 매수 수수료.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from stockbot.domain import ZERO, Fill, Position


class PortfolioError(ValueError):
    """체결을 반영할 수 없음 (현금 부족, 보유 수량 초과)."""


@dataclass(frozen=True)
class RealizedTrade:
    """매도 체결 1건의 실현손익."""

    fill: Fill
    pnl: Decimal
    entry_price: Decimal


class Portfolio:
    def __init__(self, cash: Decimal, currency: str = "KRW") -> None:
        if cash < 0:
            raise PortfolioError(f"초기 현금은 0 이상이어야 합니다: {cash}")
        self.cash = Decimal(cash)
        self.currency = currency
        self.positions: dict[str, Position] = {}
        self.realized_pnl = ZERO
        self.total_fees = ZERO
        self.realized: list[RealizedTrade] = []
        self.fills: list[Fill] = []

    # ── 조회 ──────────────────────────────────────────────
    def position(self, symbol: str) -> Position:
        return self.positions.get(symbol) or Position(symbol)

    def position_qty(self, symbol: str) -> Decimal:
        p = self.positions.get(symbol)
        return p.quantity if p else ZERO

    def market_value(self, prices: Mapping[str, Decimal]) -> Decimal:
        """보유 종목 평가금액. 가격이 없는 종목은 평균단가로 평가."""
        total = ZERO
        for sym, p in self.positions.items():
            total += p.quantity * prices.get(sym, p.avg_price)
        return total

    def equity(self, prices: Mapping[str, Decimal]) -> Decimal:
        return self.cash + self.market_value(prices)

    # ── 변경 ──────────────────────────────────────────────
    def apply_fill(self, fill: Fill) -> Decimal:
        """체결 반영. 이번 체결의 실현손익을 돌려준다 (매수는 0)."""
        if fill.quantity <= 0 or fill.price <= 0:
            raise PortfolioError(f"잘못된 체결: {fill}")
        if fill.side == "BUY":
            pnl = self._buy(fill)
        elif fill.side == "SELL":
            pnl = self._sell(fill)
        else:  # pragma: no cover - Literal 로 막혀 있음
            raise PortfolioError(f"알 수 없는 side: {fill.side}")
        self.total_fees += fill.fees
        self.fills.append(fill)
        return pnl

    def _buy(self, fill: Fill) -> Decimal:
        cost = fill.gross + fill.fees
        if cost > self.cash:
            raise PortfolioError(f"현금 부족: 필요 {cost}, 보유 {self.cash} ({fill.symbol})")
        pos = self.positions.setdefault(fill.symbol, Position(fill.symbol))
        new_qty = pos.quantity + fill.quantity
        pos.avg_price = (pos.quantity * pos.avg_price + fill.gross) / new_qty
        pos.quantity = new_qty
        pos.cost_fees += fill.fees
        self.cash -= cost
        return ZERO

    def _sell(self, fill: Fill) -> Decimal:
        pos = self.positions.get(fill.symbol)
        held = pos.quantity if pos else ZERO
        if pos is None or fill.quantity > held:
            raise PortfolioError(f"보유 수량 초과 매도: 보유 {held}, 매도 {fill.quantity} ({fill.symbol})")
        buy_fees = pos.cost_fees * fill.quantity / pos.quantity
        pnl = (fill.price - pos.avg_price) * fill.quantity - fill.fees - buy_fees
        entry = pos.avg_price
        self.cash += fill.gross - fill.fees
        pos.quantity -= fill.quantity
        pos.cost_fees -= buy_fees
        if pos.quantity == 0:
            del self.positions[fill.symbol]
        self.realized_pnl += pnl
        self.realized.append(RealizedTrade(fill=fill, pnl=pnl, entry_price=entry))
        return pnl
