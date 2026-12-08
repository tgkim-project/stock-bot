"""이벤트 기반 백테스트 엔진 (단일 통화).

타임라인의 각 시각 t 에서 순서대로:
  1. 직전 봉에서 낸 주문을 t 봉의 **시가**로 체결 (매도 먼저 → 현금 확보 후 매수)
     - MARKET: 시가 ± 슬리피지
     - LIMIT : 봉 안에서 지정가에 닿으면 체결 (시가가 더 유리하면 시가). 1봉 동안만 유효
  2. t 봉을 히스토리에 추가 (전략은 t 봉까지만 볼 수 있다)
  3. start 이후면 전략 on_bar → 신호 → 수량 계산 → 다음 봉에 체결될 대기 주문
  4. 종가 기준 평가자산 기록

봉 종가로 신호를 만들고 같은 봉 종가로 체결하는 '미래 참조'를 구조적으로 막는다.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from stockbot.data.bars import Bar
from stockbot.domain import ZERO, Fill, OrderRequest, Position
from stockbot.execution.costs import CostModel
from stockbot.execution.sizing import floor_qty, order_for_signal
from stockbot.market import market_date, regular_hours
from stockbot.portfolio import Portfolio, RealizedTrade
from stockbot.strategy.base import Strategy

log = logging.getLogger(__name__)


class BacktestError(ValueError):
    pass


@dataclass(frozen=True)
class EquityPoint:
    ts: datetime
    equity: Decimal
    cash: Decimal
    invested: Decimal  # 보유 종목 평가금액


@dataclass(frozen=True)
class SkippedOrder:
    ts: datetime
    order: OrderRequest
    reason: str


@dataclass
class BacktestResult:
    strategy: str
    timeframe: str
    currency: str
    initial_cash: Decimal
    equity_curve: list[EquityPoint] = field(default_factory=list)
    fills: list[Fill] = field(default_factory=list)
    realized: list[RealizedTrade] = field(default_factory=list)
    skipped: list[SkippedOrder] = field(default_factory=list)
    final_cash: Decimal = ZERO
    final_positions: dict[str, Position] = field(default_factory=dict)
    last_prices: dict[str, Decimal] = field(default_factory=dict)
    total_fees: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    # 종목별 단순 보유(buy & hold) 비교: (시작 종가, 마지막 종가)
    benchmark: dict[str, tuple[Decimal, Decimal]] = field(default_factory=dict)

    @property
    def final_equity(self) -> Decimal:
        return self.equity_curve[-1].equity if self.equity_curve else self.initial_cash


class _Context:
    """StrategyContext 구현. 엔진 상태를 읽기 전용으로 노출."""

    def __init__(self, engine: BacktestEngine) -> None:
        self._e = engine

    @property
    def now(self) -> datetime:
        assert self._e.now is not None
        return self._e.now

    @property
    def cash(self) -> Decimal:
        return self._e.portfolio.cash

    @property
    def equity(self) -> Decimal:
        return self._e.portfolio.equity(self._e.last_prices)

    def position(self, symbol: str) -> Position:
        return self._e.portfolio.position(symbol)

    def history(self, symbol: str, n: int) -> Sequence[Bar]:
        if n <= 0:
            return []
        return self._e.history.get(symbol, [])[-n:]

    def last_price(self, symbol: str) -> Decimal | None:
        return self._e.last_prices.get(symbol)


class BacktestEngine:
    def __init__(
        self,
        strategy: Strategy,
        bars: Mapping[str, Sequence[Bar]],
        *,
        cash: Decimal,
        costs: CostModel,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> None:
        missing = [s for s in strategy.symbols if not bars.get(s)]
        if missing:
            raise BacktestError(f"봉 데이터가 없는 종목: {', '.join(missing)}")
        currencies = {b.currency for s in strategy.symbols for b in bars[s]}
        if len(currencies) != 1:
            raise BacktestError(f"한 번의 백테스트에는 한 통화만 쓸 수 있습니다: {sorted(currencies)}")
        self.currency = currencies.pop()
        self.strategy = strategy
        self.costs = costs
        self.start = start
        self.end = end
        self.portfolio = Portfolio(cash, self.currency)
        self.initial_cash = Decimal(cash)

        # ts → [해당 시각의 봉들]
        self._timeline: dict[datetime, list[Bar]] = {}
        for sym in strategy.symbols:
            for b in bars[sym]:
                if b.symbol != sym:
                    raise BacktestError(f"{sym} 데이터에 다른 종목 봉이 섞여 있습니다: {b.symbol}")
                if end is not None and b.ts > end:
                    continue
                self._timeline.setdefault(b.ts, []).append(b)

        self.now: datetime | None = None
        self.history: dict[str, list[Bar]] = {s: [] for s in strategy.symbols}
        self.last_prices: dict[str, Decimal] = {}
        self.pending: dict[str, OrderRequest] = {}
        self.ctx = _Context(self)
        self.result = BacktestResult(
            strategy=strategy.name,
            timeframe=str(strategy.timeframe),
            currency=self.currency,
            initial_cash=self.initial_cash,
        )

    def _active(self, ts: datetime) -> bool:
        return self.start is None or ts >= self.start

    # ── 체결 ──────────────────────────────────────────────
    def _reference_price(self, order: OrderRequest, bar: Bar) -> Decimal | None:
        if order.order_type == "MARKET":
            return self.costs.fill_price(order.side, bar.open)
        limit = order.limit_price
        assert limit is not None
        if order.side == "BUY":
            return min(bar.open, limit) if bar.low <= limit else None
        return max(bar.open, limit) if bar.high >= limit else None

    def _execute(self, order: OrderRequest, bar: Bar) -> None:
        price = self._reference_price(order, bar)
        if price is None:
            self.result.skipped.append(SkippedOrder(bar.ts, order, "지정가 미도달"))
            return
        qty = order.quantity
        if order.side == "BUY":
            per_share = price * (1 + self.costs.commission_rate)
            affordable = floor_qty(self.portfolio.cash / per_share) if per_share > 0 else ZERO
            if affordable < qty:
                if affordable <= 0:
                    self.result.skipped.append(SkippedOrder(bar.ts, order, "현금 부족"))
                    return
                qty = affordable
        else:
            held = self.portfolio.position_qty(order.symbol)
            qty = min(qty, held)
            if qty <= 0:
                self.result.skipped.append(SkippedOrder(bar.ts, order, "보유 수량 없음"))
                return

        notional = qty * price
        fill = Fill(
            symbol=order.symbol,
            side=order.side,
            quantity=qty,
            price=price,
            ts=bar.ts,
            commission=self.costs.commission(notional),
            tax=self.costs.tax(order.side, notional),
            order_id=f"bt-{len(self.result.fills) + 1}",
        )
        self.portfolio.apply_fill(fill)
        self.result.fills.append(fill)
        self.strategy.on_fill(fill, self.ctx)

    def _intraday_phase(self, bar: Bar) -> str:
        """당일 청산이 켜져 있으면: 정규장 전은 매수 금지, 마감 전 구간은 strategy.intraday 규칙 (기본 정규장 시간)."""
        spec = self.strategy.intraday
        if not spec.flatten:
            return "normal"
        opens, closes = regular_hours(bar.symbol, market_date(bar.symbol, bar.ts))
        if bar.ts < opens:
            return "no_entry"
        return spec.phase(bar.ts, closes)

    # ── 메인 루프 ──────────────────────────────────────────
    def run(self) -> BacktestResult:
        started = False
        first_close: dict[str, Decimal] = {}
        for ts in sorted(self._timeline):
            bars_now = sorted(self._timeline[ts], key=lambda b: b.symbol)
            self.now = ts

            # 1. 대기 주문 체결 (매도 먼저)
            due = [(self.pending.pop(b.symbol), b) for b in bars_now if b.symbol in self.pending]
            for order, bar in sorted(due, key=lambda x: x[0].side != "SELL"):
                self._execute(order, bar)

            # 2. 히스토리/가격 갱신
            for b in bars_now:
                self.history[b.symbol].append(b)
                self.last_prices[b.symbol] = b.close

            if not self._active(ts):
                continue
            if not started:
                self.strategy.on_start(self.ctx)
                started = True
            for b in bars_now:
                first_close.setdefault(b.symbol, b.close)

            # 3. 전략 → 대기 주문
            for b in bars_now:
                phase = self._intraday_phase(b)
                for sig in self.strategy.on_bar(b, self.ctx):
                    if sig.symbol not in self.history:
                        log.warning("전략 종목 목록에 없는 신호 무시: %s", sig.symbol)
                        continue
                    price = self.last_prices.get(sig.symbol)
                    if price is None:
                        continue
                    order = order_for_signal(
                        sig,
                        equity=self.ctx.equity,
                        price=price,
                        current_qty=self.portfolio.position_qty(sig.symbol),
                    )
                    if order is not None and order.side == "BUY" and phase != "normal":
                        self.result.skipped.append(SkippedOrder(b.ts, order, "당일 청산: 신규 매수 금지 시간"))
                        order = None
                    if order is None:
                        self.pending.pop(sig.symbol, None)
                    else:
                        self.pending[sig.symbol] = order
                if phase == "flatten":
                    held = self.portfolio.position_qty(b.symbol)
                    if held > 0:
                        self.pending[b.symbol] = OrderRequest(
                            b.symbol, "SELL", held, reason="당일 청산", liquidation=True
                        )

            # 4. 평가자산 기록
            invested = self.portfolio.market_value(self.last_prices)
            self.result.equity_curve.append(
                EquityPoint(ts, self.portfolio.cash + invested, self.portfolio.cash, invested)
            )

        r = self.result
        r.realized = list(self.portfolio.realized)
        r.final_cash = self.portfolio.cash
        r.final_positions = {
            s: Position(p.symbol, p.quantity, p.avg_price) for s, p in self.portfolio.positions.items()
        }
        r.last_prices = dict(self.last_prices)
        r.total_fees = self.portfolio.total_fees
        r.realized_pnl = self.portfolio.realized_pnl
        r.benchmark = {s: (first_close[s], self.last_prices[s]) for s in first_close}
        return r
