"""잔고 대사: 브로커가 말하는 보유 수량·현금 vs OMS 장부(체결 기록으로 쌓은 Portfolio).

불일치가 있으면 킬스위치를 켠다 (불확실하면 멈춤). 브로커가 진실이므로 장부를 고치지는 않는다 — 사람이 확인.
대상은 전략 종목만 (실계좌에는 봇과 무관한 보유 종목이 있을 수 있다).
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
    ) -> None:
        self.broker = broker
        self.ledger = ledger
        self.kill = kill
        self.symbols = list(symbols)
        self.check_cash = check_cash
        self.cash_tolerance = cash_tolerance

    async def run(self) -> ReconcileReport:
        mismatches: list[str] = []
        positions = await self.broker.positions()
        for sym in self.symbols:
            b = positions.get(sym, ZERO)
            mine = self.ledger.position_qty(sym)
            if b != mine:
                mismatches.append(f"{sym} 수량 브로커 {b} / 장부 {mine}")
        if self.check_cash:
            cash = await self.broker.cash()
            if abs(cash - self.ledger.cash) > self.cash_tolerance:
                mismatches.append(f"현금 브로커 {cash} / 장부 {self.ledger.cash}")
        report = ReconcileReport(mismatches)
        if not report.ok:
            self.kill.trip("잔고 불일치: " + "; ".join(mismatches))
        return report
