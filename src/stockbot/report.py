"""일일 리포트: 장 마감 후 그날의 손익·거래 요약.

날짜는 그 시장의 현지 날짜다 (미국 종목은 뉴욕 날짜). 시작 자산은 그날 봇이 처음 본 평가자산이라
장 중간에 켰으면 그 시점부터의 변화다.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, tzinfo
from decimal import Decimal

from stockbot.check import _money
from stockbot.domain import ZERO
from stockbot.portfolio import Portfolio
from stockbot.storage.orders import DailyResult


def build_daily(
    *,
    broker: str,
    strategy: str,
    day: date,
    tz: tzinfo,
    portfolio: Portfolio,
    prices: Mapping[str, Decimal],
    start_equity: Decimal | None,
    orders: int,
) -> DailyResult:
    fills = [f for f in portfolio.fills if f.ts.astimezone(tz).date() == day]
    realized = sum((r.pnl for r in portfolio.realized if r.fill.ts.astimezone(tz).date() == day), ZERO)
    return DailyResult(
        broker=broker,
        strategy=strategy,
        day=day,
        currency=portfolio.currency,
        start_equity=start_equity,
        end_equity=portfolio.equity(prices),
        cash=portfolio.cash,
        realized_pnl=realized,
        fees=sum((f.fees for f in fills), ZERO),
        orders=orders,
        fills=len(fills),
    )


def _signed(value: Decimal, currency: str) -> str:
    return ("+" if value > 0 else "") + _money(value, currency)


def _pct(part: Decimal, whole: Decimal) -> str:
    return f"{float(part / whole) * 100:+.2f}%" if whole else "-"


def format_daily(
    r: DailyResult,
    portfolio: Portfolio,
    prices: Mapping[str, Decimal],
    *,
    title: str = "일일 리포트",
    kill_reason: str | None = None,
) -> str:
    cur = r.currency
    lines = [f"[{title}] {r.strategy} {r.day} ({r.broker})"]
    eq = f"자산 {_money(r.end_equity, cur)}"
    if r.change is not None and r.start_equity:
        eq += f" (시작 대비 {_signed(r.change, cur)}, {_pct(r.change, r.start_equity)})"
    lines.append(eq)
    lines.append(f"현금 {_money(r.cash, cur)} | 실현손익 {_signed(r.realized_pnl, cur)} | 비용 {_money(r.fees, cur)}")
    lines.append(f"주문 {r.orders}건, 체결 {r.fills}건")
    if portfolio.positions:
        for sym, p in sorted(portfolio.positions.items()):
            last = prices.get(sym, p.avg_price)
            unreal = (last - p.avg_price) * p.quantity
            lines.append(
                f"보유 {sym} {p.quantity.normalize():f}주 평균 {_money(p.avg_price, cur)} 현재 {_money(last, cur)} "
                f"(평가손익 {_signed(unreal, cur)}, {_pct(last - p.avg_price, p.avg_price)})"
            )
    else:
        lines.append("보유 종목 없음")
    if kill_reason is not None:
        lines.append(f"킬스위치 작동 중: {kill_reason}")
    return "\n".join(lines)


def format_history(rows: list[DailyResult]) -> list[str]:
    """`stockbot report` 표."""
    out = [f"{'날짜':<10} {'시작 자산':>16} {'종료 자산':>16} {'변화':>8} {'실현손익':>14} {'주문':>4} {'체결':>4}"]
    for r in rows:
        start = _money(r.start_equity, r.currency) if r.start_equity is not None else "-"
        change = _pct(r.change, r.start_equity) if r.change is not None and r.start_equity else "-"
        out.append(
            f"{r.day.isoformat():<10} {start:>16} {_money(r.end_equity, r.currency):>16} {change:>8} "
            f"{_signed(r.realized_pnl, r.currency):>14} {r.orders:>4} {r.fills:>4}"
        )
    return out
