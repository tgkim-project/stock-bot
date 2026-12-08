"""주문 전 리스크 검사. 하나라도 걸리면 주문하지 않는다.

순서: 킬스위치 → 허용 종목 → 장 시간 → 종목 상태 → 주문 횟수 → 현재가 → 지정가 이탈 → 금액·비중·일일 손실.
매도(포지션 축소)는 금액·비중·일일 손실 규칙에서 제외한다 (위험을 줄이는 방향이므로).
당일 청산 매도(liquidation)는 하루 주문 수 한도에서도 제외한다 (한도 때문에 밤새 들고 가지 않게).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Protocol

from stockbot.clock import KST
from stockbot.config import RiskConfig
from stockbot.domain import ZERO, OrderRequest
from stockbot.risk.kill_switch import KillSwitch


class SessionCheck(Protocol):
    async def is_open(self, symbol: str, now: datetime) -> bool: ...


class SymbolCheck(Protocol):
    def blocked_reason(self, symbol: str) -> str | None: ...


@dataclass(frozen=True)
class RiskDecision:
    ok: bool
    reason: str = ""


@dataclass(frozen=True)
class AccountSnapshot:
    now: datetime
    equity: Decimal
    cash: Decimal
    positions: Mapping[str, Decimal]
    prices: Mapping[str, Decimal]
    day_start_equity: Decimal | None = None
    open_buy_value: Decimal = ZERO  # 미체결 매수 금액

    def position_value(self, symbol: str) -> Decimal:
        return self.positions.get(symbol, ZERO) * self.prices.get(symbol, ZERO)

    @property
    def invested(self) -> Decimal:
        return sum((self.position_value(s) for s in self.positions), ZERO)


def _pct(x: Decimal) -> str:
    return f"{float(x) * 100:.1f}%"


@dataclass
class RiskManager:
    cfg: RiskConfig
    kill: KillSwitch
    guard: SymbolCheck
    session: SessionCheck
    whitelist: Sequence[str]
    currency: str
    orders_today: int = 0
    tz: tzinfo = KST  # 하루 경계 (미국 종목은 뉴욕 시간)
    _recent: deque[datetime] = field(default_factory=deque)
    _day: date | None = None

    def record(self, now: datetime) -> None:
        """주문을 실제로 보냈을 때 호출 (횟수 한도 집계)."""
        self._roll_day(now)
        self._recent.append(now)
        self.orders_today += 1

    def _roll_day(self, now: datetime) -> None:
        today = now.astimezone(self.tz).date()
        if self._day is None:
            self._day = today
        elif today != self._day:
            self._day = today
            self.orders_today = 0
        while self._recent and now - self._recent[0] >= timedelta(minutes=1):
            self._recent.popleft()

    async def check(self, req: OrderRequest, acct: AccountSnapshot) -> RiskDecision:
        cfg = self.cfg
        if self.kill.active:
            return RiskDecision(False, f"킬스위치 작동 중 ({self.kill.path}): {self.kill.reason()}")
        if req.symbol not in self.whitelist:
            return RiskDecision(False, f"허용 목록에 없는 종목: {req.symbol}")
        if not await self.session.is_open(req.symbol, acct.now):
            return RiskDecision(False, "장 운영 시간이 아님")
        blocked = self.guard.blocked_reason(req.symbol)
        if blocked:
            return RiskDecision(False, blocked)

        self._roll_day(acct.now)
        if len(self._recent) >= cfg.max_orders_per_minute:
            return RiskDecision(False, f"분당 주문 한도({cfg.max_orders_per_minute}건) 도달")
        if self.orders_today >= cfg.max_orders_per_day and not req.liquidation:
            return RiskDecision(False, f"일 주문 한도({cfg.max_orders_per_day}건) 도달")

        price = acct.prices.get(req.symbol)
        if price is None or price <= 0:
            return RiskDecision(False, "현재가를 모름")
        if req.order_type == "LIMIT":
            assert req.limit_price is not None
            dev = abs(req.limit_price / price - 1)
            if dev > cfg.max_price_deviation_pct:
                return RiskDecision(False, f"지정가가 현재가에서 {_pct(dev)} 벗어남 (한도 {_pct(cfg.max_price_deviation_pct)})")

        notional = req.quantity * (req.limit_price or price)
        cap = cfg.max_order_value.get(self.currency)
        if cap is not None and notional > cap:
            return RiskDecision(False, f"주문 금액 {notional:,.0f} 이 한도 {cap:,.0f} 초과")
        if req.side == "SELL":
            return RiskDecision(True)

        equity = acct.equity
        if equity <= 0:
            return RiskDecision(False, "평가자산이 0 이하")
        if notional > equity * cfg.max_order_pct:
            return RiskDecision(False, f"매수 1건 {_pct(notional / equity)} > 한도 {_pct(cfg.max_order_pct)}")
        after = acct.position_value(req.symbol) + notional
        if after > equity * cfg.max_position_pct:
            return RiskDecision(False, f"종목 비중 {_pct(after / equity)} > 한도 {_pct(cfg.max_position_pct)}")
        gross = acct.invested + acct.open_buy_value + notional
        if gross > equity * cfg.max_gross_pct:
            return RiskDecision(False, f"총 투자 비중 {_pct(gross / equity)} > 한도 {_pct(cfg.max_gross_pct)}")
        start = acct.day_start_equity
        if start and start > 0 and equity <= start * (1 - cfg.daily_loss_pct):
            return RiskDecision(False, f"당일 손실 {_pct(1 - equity / start)} ≥ {_pct(cfg.daily_loss_pct)} → 신규 매수 중단")
        return RiskDecision(True)
