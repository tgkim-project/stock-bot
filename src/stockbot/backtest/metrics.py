"""백테스트 성과 지표.

- 수익률·MDD 는 Decimal 로, 샤프 등 통계량은 float 로 계산한다 (보고용).
- 샤프 비율: 평가자산을 KST 날짜별 마지막 값으로 묶은 일간 수익률 기준, 연율화 √252, 무위험 수익률 0.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from stockbot.backtest.engine import BacktestResult
from stockbot.clock import KST

TRADING_DAYS = 252


@dataclass(frozen=True)
class Metrics:
    start: datetime | None
    end: datetime | None
    initial_equity: Decimal
    final_equity: Decimal
    total_return: Decimal  # 0.1 = +10%
    cagr: float | None
    max_drawdown: Decimal  # -0.2 = -20%
    sharpe: float | None
    n_fills: int
    n_sells: int
    win_rate: float | None  # 이익 난 매도 체결 비율
    realized_pnl: Decimal
    total_fees: Decimal
    exposure: float  # 종목을 보유한 구간 비율


def max_drawdown(values: list[Decimal]) -> Decimal:
    peak: Decimal | None = None
    worst = Decimal(0)
    for v in values:
        if peak is None or v > peak:
            peak = v
        if peak and peak > 0:
            dd = v / peak - 1
            worst = min(worst, dd)
    return worst


def daily_returns(points: list[tuple[datetime, Decimal]]) -> list[float]:
    by_day: dict[object, Decimal] = {}
    for ts, eq in points:
        by_day[ts.astimezone(KST).date()] = eq  # 그날 마지막 값
    closes = [float(v) for _, v in sorted(by_day.items())]
    return [b / a - 1 for a, b in zip(closes, closes[1:]) if a > 0]


def sharpe_ratio(returns: list[float]) -> float | None:
    if len(returns) < 2:
        return None
    sd = statistics.stdev(returns)
    if sd == 0:
        return None
    return statistics.fmean(returns) / sd * math.sqrt(TRADING_DAYS)


def compute_metrics(r: BacktestResult) -> Metrics:
    curve = r.equity_curve
    initial = r.initial_cash
    final = r.final_equity
    total_return = final / initial - 1 if initial > 0 else Decimal(0)

    start = curve[0].ts if curve else None
    end = curve[-1].ts if curve else None
    cagr: float | None = None
    if start and end and initial > 0 and final > 0:
        years = (end - start).total_seconds() / (365.25 * 86400)
        if years >= 1 / 12:  # 한 달 미만은 연율화가 의미 없다
            cagr = (float(final) / float(initial)) ** (1 / years) - 1

    sells = [t for t in r.realized]
    wins = sum(1 for t in sells if t.pnl > 0)
    return Metrics(
        start=start,
        end=end,
        initial_equity=initial,
        final_equity=final,
        total_return=total_return,
        cagr=cagr,
        max_drawdown=max_drawdown([p.equity for p in curve]),
        sharpe=sharpe_ratio(daily_returns([(p.ts, p.equity) for p in curve])),
        n_fills=len(r.fills),
        n_sells=len(sells),
        win_rate=(wins / len(sells)) if sells else None,
        realized_pnl=r.realized_pnl,
        total_fees=r.total_fees,
        exposure=(sum(1 for p in curve if p.invested > 0) / len(curve)) if curve else 0.0,
    )
