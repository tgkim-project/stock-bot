"""페이퍼 트레이딩 런너: 실시간 시세로 전략을 돌리고 가상으로 체결한다.

    stockbot paper config/strategies/sma_cross.yaml [--minutes 30] [--cash 10000] [--reset]

구성:
  LiveBarFeed (REST 1분봉 → 완성 봉)  ─┐
  WsClient (실시간 체결 → 현재가)     ─┼─▶ Strategy.on_bar → Signal → sizing → OMS(리스크 → DB → PaperBroker)
  MarketCalendar / SymbolGuard        ─┘                                            └─▶ 체결 → 장부·전략 on_fill
  Reconciler (매 주기 브로커 vs 장부 대사, 불일치 시 킬스위치)

**토스 주문 API 는 호출하지 않는다.** 조회 API 와 시세(웹소켓)만 쓴다.
페이퍼 계좌(초기 현금·체결 기록)는 DB 에 남아 다음 실행에서 이어진다. --reset 으로 초기화.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx

from stockbot.broker.paper import PaperBroker
from stockbot.check import Printer, _money, explain
from stockbot.clock import KST, kst_midnight, now_utc
from stockbot.config import AppConfig, ConfigError, Secrets
from stockbot.data.bars import Bar
from stockbot.data.calendar import MarketCalendar
from stockbot.data.live import LiveBarFeed
from stockbot.domain import ZERO, Fill, Position, Signal
from stockbot.execution.costs import CostModel
from stockbot.execution.sizing import order_for_signal
from stockbot.market import currency_of, market_of
from stockbot.oms.order_manager import OrderManager
from stockbot.oms.reconciler import Reconciler
from stockbot.portfolio import Portfolio
from stockbot.risk import AccountSnapshot, KillSwitch, RiskManager, SessionHours, SymbolGuard
from stockbot.storage import connect
from stockbot.storage.orders import OrderStore
from stockbot.strategy import Strategy, StrategyError, load_strategy
from stockbot.toss.client import TossClient
from stockbot.toss.errors import TossError
from stockbot.toss.ws import Connector, WsClient, parse_trade, websockets_connector

log = logging.getLogger(__name__)

HISTORY_LIMIT = 5000


class LiveContext:
    """StrategyContext 구현 (페이퍼/실시간)."""

    def __init__(self, portfolio: Portfolio, clock: Callable[[], datetime]) -> None:
        self._pf = portfolio
        self._clock = clock
        self.prices: dict[str, Decimal] = {}
        self._price_ts: dict[str, datetime] = {}
        self._history: dict[str, list[Bar]] = {}
        self.ticks = 0

    def update_price(self, symbol: str, price: Decimal, ts: datetime) -> None:
        """더 최신 정보일 때만 현재가를 바꾼다 (웹소켓 체결가 vs 완성 봉 종가)."""
        prev = self._price_ts.get(symbol)
        if prev is None or ts >= prev:
            self.prices[symbol] = price
            self._price_ts[symbol] = ts

    @property
    def now(self) -> datetime:
        return self._clock()

    @property
    def cash(self) -> Decimal:
        return self._pf.cash

    @property
    def equity(self) -> Decimal:
        return self._pf.equity(self.prices)

    def position(self, symbol: str) -> Position:
        return self._pf.position(symbol)

    def history(self, symbol: str, n: int) -> Sequence[Bar]:
        return self._history.get(symbol, [])[-n:] if n > 0 else []

    def last_price(self, symbol: str) -> Decimal | None:
        return self.prices.get(symbol)

    def add_bar(self, bar: Bar) -> None:
        h = self._history.setdefault(bar.symbol, [])
        if h and bar.ts <= h[-1].ts:
            return
        h.append(bar)
        if len(h) > HISTORY_LIMIT:
            del h[: len(h) - HISTORY_LIMIT]


def _fmt(ts: datetime) -> str:
    return f"{ts.astimezone(KST):%m-%d %H:%M}"


class PaperRunner:
    def __init__(
        self,
        config: AppConfig,
        strategy: Strategy,
        toss: TossClient,
        store: OrderStore,
        *,
        broker_pf: Portfolio,
        ledger: Portfolio,
        currency: str,
        out: Printer,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]],
        ws_connector: Connector,
    ) -> None:
        self.config = config
        self.strategy = strategy
        self.symbols = strategy.symbols
        self.out = out
        self._clock = clock
        self._sleep = sleep
        self.currency = currency
        self.ctx = LiveContext(broker_pf, clock)
        self.broker_pf = broker_pf

        rest = toss.rest
        markets = {market_of(s) for s in self.symbols}
        calendar = MarketCalendar(rest) if "kr" in markets else None
        self.session = SessionHours(calendar)
        self.guard = SymbolGuard(rest, config.risk.block_warnings, clock=clock)
        c = config.backtest.costs_for(currency)
        self.broker = PaperBroker(
            broker_pf, CostModel(c.commission_rate, c.sell_tax_rate, c.slippage_bps), session=self.session, clock=clock
        )
        self.kill = KillSwitch(config.kill_switch_path)
        today = kst_midnight(clock().astimezone(KST).date())
        self.risk = RiskManager(
            config.risk, self.kill, self.guard, self.session, self.symbols, currency,
            orders_today=store.count_since("paper", strategy.name, today),
        )
        self.oms = OrderManager(
            strategy.name, self.broker, store, self.risk, self.kill, ledger, clock=clock, on_fill=self._on_fill
        )
        self.reconciler = Reconciler(self.broker, ledger, self.kill, self.symbols)
        self.feed = LiveBarFeed(rest, self.symbols, strategy.timeframe, clock=clock)
        assert toss.tokens is not None
        self.ws = WsClient(config.toss.ws_url, toss.tokens, connector=ws_connector)
        self.ws.add_handler(self._on_ws)
        self.ws.on_connected = self._on_ws_connected
        self.day: object = None
        self.day_start_equity: Decimal | None = None
        self.bars_seen = 0
        self.session_fills: list[Fill] = []
        self.errors = 0

    # ── 이벤트 ────────────────────────────────────────────
    async def _on_ws(self, topic: str, data: dict) -> None:
        if not topic.startswith("trade:"):
            return
        t = parse_trade(topic, data)
        if t.symbol not in self.symbols:
            return
        self.ctx.update_price(t.symbol, t.price, t.ts)
        self.ctx.ticks += 1
        await self.broker.on_price(t.symbol, t.price, t.ts)

    async def _on_ws_connected(self, reconnect: bool) -> None:
        if reconnect:
            log.info("웹소켓 재연결 → 주문 상태 재동기화")
            await self.oms.resync()

    def _on_fill(self, fill: Fill) -> None:
        self.session_fills.append(fill)
        self.out(
            f"[체결] {_fmt(fill.ts)} {fill.side} {fill.symbol} {fill.quantity.normalize():f}주 "
            f"@ {_money(fill.price, self.currency)} (비용 {_money(fill.fees, self.currency)})"
        )
        self.strategy.on_fill(fill, self.ctx)

    # ── 신호 처리 ─────────────────────────────────────────
    def snapshot(self) -> AccountSnapshot:
        return AccountSnapshot(
            now=self._clock(),
            equity=self.ctx.equity,
            cash=self.broker_pf.cash,
            positions={s: p.quantity for s, p in self.broker_pf.positions.items()},
            prices=dict(self.ctx.prices),
            day_start_equity=self.day_start_equity,
            open_buy_value=self.oms.open_buy_value(self.ctx.prices),
        )

    async def handle_signal(self, sig: Signal) -> None:
        if sig.symbol not in self.symbols:
            log.warning("전략 종목이 아닌 신호 무시: %s", sig.symbol)
            return
        price = self.ctx.prices.get(sig.symbol)
        if price is None:
            self.out(f"[신호] {sig.symbol} {sig.reason} → 현재가가 없어 주문 안 함")
            return
        req = order_for_signal(
            sig, equity=self.ctx.equity, price=price, current_qty=self.broker_pf.position_qty(sig.symbol)
        )
        if req is None:
            return
        o = await self.oms.submit(req, self.snapshot())
        head = f"[신호] {sig.symbol} {sig.reason} → {req.side} {req.quantity.normalize():f}주"
        if o is None:
            self.out(f"{head} 주문 안 함: {self.oms.last_rejection}")
        else:
            self.out(f"{head} 주문 {o.client_order_id} ({o.status}{' - ' + o.error if o.error else ''})")

    async def on_bars(self, bars: list[Bar]) -> None:
        for bar in bars:
            self.bars_seen += 1
            self.ctx.add_bar(bar)
            self.ctx.update_price(bar.symbol, bar.close, bar.ts)
            await self.broker.on_price(bar.symbol, bar.close, bar.ts)
            for sig in self.strategy.on_bar(bar, self.ctx):
                await self.handle_signal(sig)
            qty = self.broker_pf.position_qty(bar.symbol)
            self.out(
                f"[봉] {_fmt(bar.ts)} {bar.symbol} 종가 {_money(bar.close, self.currency)} | "
                f"자산 {_money(self.ctx.equity, self.currency)} 현금 {_money(self.broker_pf.cash, self.currency)} "
                f"보유 {qty.normalize():f}"
            )

    # ── 메인 루프 ─────────────────────────────────────────
    async def start(self) -> None:
        await self.guard.refresh(self.symbols)
        await self.oms.restore()
        warm = await self.feed.warmup(max(self.strategy.warmup, 1))
        for sym, bars in warm.items():
            for b in bars:
                self.ctx.add_bar(b)
            if bars:
                self.ctx.update_price(sym, bars[-1].close, bars[-1].ts)
        channel = f"trade:{market_of(self.symbols[0])}"
        await self.ws.set_subscriptions({channel: self.symbols})
        self.strategy.on_start(self.ctx)
        now = self._clock()
        opened = [s for s in self.symbols if await self.session.is_open(s, now)]
        self.out(
            f"페이퍼 시작: {self.strategy.name} ({self.strategy.timeframe}) {', '.join(self.symbols)} | "
            f"자산 {_money(self.ctx.equity, self.currency)} | 과거 봉 {sum(len(v) for v in warm.values())}개 | "
            f"장 열림: {', '.join(opened) or '없음'}"
        )
        if self.kill.active:
            self.out(f"⚠ 킬스위치 작동 중 → 신규 주문 안 함: {self.kill.reason()} ({self.kill.path} 삭제 시 해제)")

    async def step(self) -> None:
        """한 주기: 새 봉 → 전략 → 주문, 그리고 대사."""
        try:
            await self.guard.refresh_if_new_day(self.symbols)
            bars = await self.feed.poll()
            self.errors = 0
        except TossError as e:
            self.errors += 1
            self.out(f"[오류] 시세 조회 실패 ({self.errors}회 연속): {explain(e)}")
            if self.errors >= self.config.risk.max_consecutive_errors and not self.kill.active:
                self.kill.trip(f"시세 조회 {self.errors}회 연속 실패: {e}")
            return
        today = self._clock().astimezone(KST).date()
        if today != self.day:
            self.day = today
            self.day_start_equity = self.ctx.equity
        await self.on_bars(bars)
        report = await self.reconciler.run()
        if not report.ok:
            self.out("[대사 불일치] " + "; ".join(report.mismatches))

    async def run(self, minutes: float | None) -> None:
        await self.start()
        ws_task = asyncio.create_task(self.ws.run())
        deadline = self._clock() + timedelta(minutes=minutes) if minutes else None
        try:
            while True:
                wait = self.feed.seconds_until_next_poll(self._clock())
                if deadline is not None:
                    left = (deadline - self._clock()).total_seconds()
                    if left <= 0:
                        break
                    wait = min(wait, left)
                await self._sleep(wait)
                if ws_task.done() and ws_task.exception() is not None:
                    raise ws_task.exception()  # type: ignore[misc]
                if deadline is not None and self._clock() >= deadline:
                    break
                await self.step()
        finally:
            await self.ws.stop()
            ws_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(ws_task, 5)

    def summary(self, initial_cash: Decimal) -> None:
        cur = self.currency
        eq = self.ctx.equity
        ret = eq / initial_cash - 1 if initial_cash > 0 else ZERO
        self.out(
            f"페이퍼 종료: 봉 {self.bars_seen}개, 체결 틱 {self.ctx.ticks}건, 주문 {self.oms.submitted}건, "
            f"체결 {len(self.session_fills)}건"
        )
        self.out(
            f"  자산 {_money(eq, cur)} (초기 대비 {float(ret) * 100:+.2f}%), 현금 {_money(self.broker_pf.cash, cur)}, "
            f"실현손익 {_money(self.broker_pf.realized_pnl, cur)}"
        )
        for sym, p in self.broker_pf.positions.items():
            last = self.ctx.prices.get(sym, p.avg_price)
            self.out(f"  보유 {sym} {p.quantity.normalize():f}주 평균 {_money(p.avg_price, cur)} 현재 {_money(last, cur)}")
        if self.oms.open:
            self.out(f"  미체결 {len(self.oms.open)}건 (다음 실행 때 정리됨)")
        if self.kill.active:
            self.out(f"  ⚠ 킬스위치 작동 중: {self.kill.reason()}")


async def run_paper(
    config: AppConfig,
    secrets: Secrets,
    strategy_path: Path,
    *,
    cash: Decimal | None = None,
    minutes: float | None = None,
    reset: bool = False,
    out: Printer = print,
    transport: httpx.AsyncBaseTransport | None = None,
    ws_connector: Connector = websockets_connector,
    clock: Callable[[], datetime] = now_utc,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    try:
        strategy = load_strategy(strategy_path)
        secrets.require_credentials()
    except (StrategyError, ConfigError) as e:
        out(str(e))
        return 2
    markets = {market_of(s) for s in strategy.symbols}
    if len(markets) != 1:
        out("페이퍼 트레이딩은 한 시장(국내 또는 미국) 종목만 지원합니다")
        return 2
    currency = currency_of(strategy.symbols[0])

    conn = connect(config.db_path)
    try:
        store = OrderStore(conn)
        if reset:
            store.reset_paper(strategy.name)
            out(f"페이퍼 계좌 초기화: {strategy.name}")
        account = store.paper_account(strategy.name)
        if account is None:
            try:
                initial = cash if cash is not None else config.backtest.cash_for(currency)
            except ConfigError as e:
                out(str(e))
                return 2
            account = store.create_paper_account(strategy.name, currency, initial, clock())
        elif cash is not None and cash != account.initial_cash:
            out(f"기존 페이퍼 계좌를 이어갑니다 (초기 현금 {_money(account.initial_cash, currency)}). 바꾸려면 --reset")
        if account.currency != currency:
            out(f"페이퍼 계좌 통화({account.currency})와 전략 통화({currency})가 다릅니다. --reset 으로 초기화하세요")
            return 2

        broker_pf = Portfolio(account.initial_cash, currency)
        ledger = Portfolio(account.initial_cash, currency)
        for f in store.load_fills("paper", strategy.name):
            broker_pf.apply_fill(f)
            ledger.apply_fill(f)

        async with TossClient(
            config.toss, secrets, token_cache=config.token_cache_path, transport=transport, sleep=sleep
        ) as toss:
            runner = PaperRunner(
                config, strategy, toss, store,
                broker_pf=broker_pf, ledger=ledger, currency=currency,
                out=out, clock=clock, sleep=sleep, ws_connector=ws_connector,
            )
            try:
                await runner.run(minutes)
            except asyncio.CancelledError:
                out("중지 요청을 받았습니다")
            except TossError as e:
                out(f"중단: {explain(e)}")
                return 1
            finally:
                runner.summary(account.initial_cash)
    finally:
        conn.close()
    return 0
