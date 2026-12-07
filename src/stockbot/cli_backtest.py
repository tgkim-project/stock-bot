"""백테스트 CLI.

    stockbot backtest config/strategies/sma_cross.yaml --since 2022-01-01 --trades 20

DB(data/stockbot.db)에 저장된 봉으로만 돈다. 데이터가 없으면 먼저 sync-data 를 실행할 것.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from stockbot.backtest import BacktestEngine, BacktestError, BacktestResult, compute_metrics
from stockbot.check import Printer, _money
from stockbot.clock import KST, kst_midnight
from stockbot.config import AppConfig, ConfigError
from stockbot.data.bars import Bar, Timeframe, resample
from stockbot.execution.costs import CostModel
from stockbot.storage import BarStore, connect
from stockbot.strategy import StrategyError, load_strategy

DISCLAIMER = "※ 과거 성과는 미래 수익을 보장하지 않습니다. 수수료·세금·슬리피지는 추정치입니다."


def load_bars(store: BarStore, symbol: str, tf: Timeframe, end: datetime | None) -> list[Bar]:
    if tf.is_daily:
        return store.load(symbol, "1d", end=end)
    assert tf.minutes is not None
    raw = store.load(symbol, "1m", end=end)
    bars = resample(raw, tf.minutes)
    if bars and raw and bars[-1].ts > raw[-1].ts:
        bars = bars[:-1]  # 마지막 버킷이 다 안 찼다
    return bars


def _pct(x: Decimal | float | None, signed: bool = True) -> str:
    if x is None:
        return "-"
    return f"{float(x) * 100:+.2f}%" if signed else f"{float(x) * 100:.1f}%"


def _fmt_ts(ts: datetime, daily: bool) -> str:
    local = ts.astimezone(KST)
    return f"{local:%Y-%m-%d}" if daily else f"{local:%Y-%m-%d %H:%M}"


def _qty(q: Decimal) -> str:
    return f"{q.normalize():,f}"


def report(r: BacktestResult, *, daily: bool, symbols: Sequence[str], trades: int, out: Printer) -> None:
    m = compute_metrics(r)
    cur = r.currency
    out(f"백테스트: {r.strategy} ({r.timeframe}) 종목 {', '.join(symbols)} / {cur}")
    if m.start and m.end:
        out(f"기간: {_fmt_ts(m.start, daily)} ~ {_fmt_ts(m.end, daily)} ({len(r.equity_curve):,}개 시점)")
    rows = [
        ("초기 자산", _money(m.initial_equity, cur)),
        ("최종 자산", _money(m.final_equity, cur)),
        ("총 수익률", _pct(m.total_return)),
        ("연환산(CAGR)", _pct(m.cagr)),
        ("최대 낙폭(MDD)", _pct(m.max_drawdown)),
        ("샤프 비율", "-" if m.sharpe is None else f"{m.sharpe:.2f}"),
        ("체결 / 매도", f"{m.n_fills} / {m.n_sells}  (승률 {_pct(m.win_rate, signed=False)})"),
        ("실현손익", _money(m.realized_pnl, cur)),
        ("수수료·세금", _money(m.total_fees, cur)),
        ("보유 구간 비율", _pct(m.exposure, signed=False)),
    ]
    for label, value in rows:
        out(f"  {label:<14}{value:>24}")

    if r.benchmark:
        out("[단순 보유(buy & hold) 비교 - 비용 제외]")
        for sym, (first, last) in r.benchmark.items():
            ret = last / first - 1 if first > 0 else Decimal(0)
            out(f"  {sym:<8}{_pct(ret):>10}  ({_money(first, cur)} → {_money(last, cur)})")

    if r.final_positions:
        out("[종료 시점 보유]")
        for sym, p in r.final_positions.items():
            last = r.last_prices.get(sym, p.avg_price)
            out(f"  {sym:<8}{_qty(p.quantity):>8}주  평균 {_money(p.avg_price, cur)}  현재 {_money(last, cur)}")

    if trades > 0 and r.fills:
        pnl_by_id = {t.fill.order_id: t.pnl for t in r.realized}
        shown = r.fills[-trades:]
        out(f"[최근 체결 {len(shown)}건 / 전체 {len(r.fills)}건]")
        for f in shown:
            pnl = pnl_by_id.get(f.order_id)
            tail = f"  손익 {_money(pnl, cur)}" if pnl is not None else ""
            out(f"  {_fmt_ts(f.ts, daily)}  {f.side:<4} {f.symbol:<8}{_qty(f.quantity):>8}주 @ {_money(f.price, cur)}{tail}")

    if r.skipped:
        reasons: dict[str, int] = {}
        for s in r.skipped:
            reasons[s.reason] = reasons.get(s.reason, 0) + 1
        out("건너뛴 주문: " + ", ".join(f"{k} {v}건" for k, v in reasons.items()))
    out(DISCLAIMER)


def run_backtest(
    config: AppConfig,
    strategy_path: Path,
    *,
    since: date | None = None,
    until: date | None = None,
    cash: Decimal | None = None,
    trades: int = 10,
    out: Printer = print,
) -> int:
    try:
        strategy = load_strategy(strategy_path)
    except StrategyError as e:
        out(str(e))
        return 2
    if since and until and since > until:
        out("--since 가 --until 보다 늦습니다")
        return 2
    if not config.db_path.exists():
        out(f"DB 가 없습니다: {config.db_path} — 먼저 stockbot sync-data 를 실행하세요")
        return 1

    tf = strategy.timeframe
    start = kst_midnight(since) if since else None
    end = kst_midnight(until + timedelta(days=1)) - timedelta(seconds=1) if until else None

    conn = connect(config.db_path)
    try:
        store = BarStore(conn)
        bars = {s: load_bars(store, s, tf, end) for s in strategy.symbols}
    finally:
        conn.close()

    empty = [s for s, b in bars.items() if not b]
    if empty:
        syms = " ".join(empty)
        out(f"데이터가 없는 종목: {', '.join(empty)} — stockbot sync-data {syms} --interval {tf.base_interval}")
        return 1

    currency = next(iter(bars.values()))[0].currency
    try:
        initial = cash if cash is not None else config.backtest.cash_for(currency)
        c = config.backtest.costs_for(currency)
        costs = CostModel(c.commission_rate, c.sell_tax_rate, c.slippage_bps)
        engine = BacktestEngine(strategy, bars, cash=initial, costs=costs, start=start, end=end)
        result = engine.run()
    except (BacktestError, ConfigError) as e:
        out(f"백테스트 오류: {e}")
        return 1

    if not result.equity_curve:
        out("지정한 기간에 봉이 없습니다")
        return 1
    report(result, daily=tf.is_daily, symbols=strategy.symbols, trades=trades, out=out)
    return 0
