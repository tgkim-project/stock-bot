"""잔고 대사: 브로커가 말하는 보유 수량·현금 vs OMS 장부(체결 기록으로 쌓은 Portfolio).

불일치가 있으면 킬스위치를 켠다 (불확실하면 멈춤). 브로커가 진실이므로 장부를 고치지는 않는다 — 사람이 확인.
대상은 전략 종목만 (실계좌에는 봇과 무관한 보유 종목이 있을 수 있다).

실거래(M6):
  - baseline: 봇 시작 시점에 봇 밖에서 들고 있던 수량. 브로커 수량에서 빼고 비교한다.
  - confirm_after: 체결 직후 잔고 반영이 늦을 수 있어, 같은 불일치가 연속 N번일 때만 킬스위치.
  - 현금은 비교하지 않는다 (실계좌 현금은 봇 예산과 무관하고 결제일(T+2)도 있다).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from stockbot.broker.base import Broker
from stockbot.domain import ZERO
from stockbot.portfolio import Portfolio
from stockbot.risk.kill_switch import KillSwitch

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReconcileReport:
    mismatches: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.mismatches


class Reconciler:
    def __init__(
        self,
        broker: Broker,
        ledger: Portfolio,
        kill: KillSwitch,
        symbols: Sequence[str],
        *,
        check_cash: bool = True,
        cash_tolerance: Decimal = ZERO,
        baseline: dict[str, Decimal] | None = None,
        confirm_after: int = 1,
    ) -> None:
        self.broker = broker
        self.ledger = ledger
        self.kill = kill
        self.symbols = list(symbols)
        self.check_cash = check_cash
        self.cash_tolerance = cash_tolerance
        self.baseline = dict(baseline or {})
        self.confirm_after = max(1, confirm_after)
        self._streak = 0
        self._last: list[str] = []

    async def run(self) -> ReconcileReport:
        mismatches: list[str] = []
        positions = await self.broker.positions()
        for sym in self.symbols:
            outside = self.baseline.get(sym, ZERO)
            b = positions.get(sym, ZERO) - outside
            mine = self.ledger.position_qty(sym)
            if b != mine:
                extra = f" (봇 외 보유 {outside} 제외)" if outside else ""
                mismatches.append(f"{sym} 수량 브로커 {b}{extra} / 장부 {mine}")
        if self.check_cash:
            cash = await self.broker.cash()
            if abs(cash - self.ledger.cash) > self.cash_tolerance:
                mismatches.append(f"현금 브로커 {cash} / 장부 {self.ledger.cash}")
        report = ReconcileReport(mismatches)
        if report.ok:
            self._streak = 0
        else:
            self._streak = self._streak + 1 if mismatches == self._last else 1
            if self._streak >= self.confirm_after:
                self.kill.trip("잔고 불일치: " + "; ".join(mismatches))
            else:
                log.warning("잔고 불일치 (%d/%d회, 다음 확인 때 같으면 킬스위치): %s",
                            self._streak, self.confirm_after, "; ".join(mismatches))
        self._last = mismatches
        return report
