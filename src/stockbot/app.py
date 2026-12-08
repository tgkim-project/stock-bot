"""페이퍼 트레이딩 런너: 실시간 시세로 전략을 돌리고 가상으로 체결한다.

    stockbot paper config/strategies/sma_cross.yaml [--minutes 30] [--cash 10000] [--reset]

구성:
  LiveBarFeed (REST 1분봉 → 완성 봉)  ─┐
  WsClient (실시간 체결 → 현재가)     ─┼─▶ Strategy.on_bar → Signal → sizing → OMS(리스크 → DB → PaperBroker)
  MarketCalendar / SymbolGuard        ─┘                                            └─▶ 체결 → 장부·전략 on_fill
  Reconciler (매 주기 브로커 vs 장부 대사, 불일치 시 킬스위치)

운영 (M5):
  - 알림(텔레그램): 시작·종료, 신호·주문 결과, 체결, 킬스위치 작동/해제, 대사 불일치, 시세 오류, 봉 끊김, 일일 리포트.
  - 명령(텔레그램, 본인 chat_id 만): /status /positions /report /stop [사유] /resume /help
  - 킬스위치가 켜지면(파일·/stop·자동) 미체결 주문을 취소하고 알린다. 해제는 사람만(/resume 또는 파일 삭제).
  - 장이 닫히는 순간 일일 리포트(DB daily_results 저장 + 알림)와 DB 백업.
  - 매 주기 data/heartbeat 갱신 (Docker HEALTHCHECK).

당일 청산 (M7, 전략 YAML intraday.flatten): 마감 entry_cutoff_minutes 전부터 신규 매수 안 함,
flatten_minutes 전부터 미체결 매수 취소 + 보유 전량 매도 (2분 넘게 안 팔리면 새 가격으로 다시).

**토스 주문 API 는 호출하지 않는다.** 조회 API 와 시세(웹소켓)만 쓴다.
페이퍼 계좌(초기 현금·체결 기록)는 DB 에 남아 다음 실행에서 이어진다. --reset 으로 초기화.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import httpx

from stockbot.broker.paper import PaperBroker
from stockbot.check import Printer, _money, explain
from stockbot.clock import KST, now_utc
from stockbot.config import AppConfig, ConfigError, Secrets
from stockbot.data.bars import Bar
from stockbot.data.calendar import MarketCalendar
from stockbot.data.live import LiveBarFeed
from stockbot.broker.base import Broker
from stockbot.domain import ZERO, Fill, OrderRequest, Position, Signal
from stockbot.execution.costs import CostModel
from stockbot.execution.sizing import order_for_signal
from stockbot.market import currency_of, market_date, market_of, market_tz
from stockbot.notify import Notifier, NullNotifier, build_notifier
from stockbot.oms.order_manager import OrderManager
from stockbot.oms.reconciler import Reconciler, ReconcileReport
from stockbot.portfolio import Portfolio
from stockbot.report import build_daily, format_daily
from stockbot.risk import AccountSnapshot, KillSwitch, RiskManager, SessionHours, SymbolGuard
from stockbot.storage import connect
from stockbot.storage.db import backup
from stockbot.storage.orders import DailyResult, OrderStore
from stockbot.strategy import Strategy, StrategyError, load_strategy
from stockbot.toss.client import TossClient
from stockbot.toss.errors import TossError
from stockbot.toss.ws import Connector, WsClient, parse_trade, websockets_connector

log = logging.getLogger(__name__)

HISTORY_LIMIT = 5000

HELP = (
    "명령:\n"
    "/status - 봇 상태 (자산, 장, 연결, 킬스위치)\n"
    "/positions - 보유 종목\n"
    "/report - 오늘 현황\n"
    "/stop [사유] - 킬스위치 켜기 (신규 주문 중단, 미체결 취소)\n"
    "/resume - 킬스위치 해제"
)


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


def _fmt(ts: datetime | None) -> str:
    return f"{ts.astimezone(KST):%m-%d %H:%M}" if ts is not None else "-"


def _duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    return (f"{days}일 " if days else "") + f"{hours}시간 {mins}분"


class PaperRunner:
    """페이퍼 실행기. 실거래(LiveRunner)는 이것을 상속해 브로커·주문 준비·대사만 바꾼다."""

    label = "페이퍼"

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
        notifier: Notifier | None = None,
    ) -> None:
        self.config = config
        self.strategy = strategy
        self.symbols = strategy.symbols
        self.store = store
        self.out = out
        self._clock = clock
        self._sleep = sleep
        self.currency = currency
        self.notifier: Notifier = notifier or NullNotifier()
        self.ctx = LiveContext(broker_pf, clock)
        self.broker_pf = broker_pf
        self.tz = market_tz(self.symbols[0])

        rest = toss.rest
        markets = {market_of(s) for s in self.symbols}
        calendar = MarketCalendar(rest) if "kr" in markets else None
        self.session = SessionHours(calendar)
        self.guard = SymbolGuard(rest, config.risk.block_warnings, clock=clock)
        self.toss = toss
        self.broker: Broker = self._make_broker(config, broker_pf, currency, clock)
        self.kill = KillSwitch(config.kill_switch_path)
        self.risk = RiskManager(
            config.risk, self.kill, self.guard, self.session, self.symbols, currency,
            orders_today=store.count_since(self.broker.name, strategy.name, self._day_start(clock())), tz=self.tz,
        )
        self.oms = OrderManager(
            strategy.name, self.broker, store, self.risk, self.kill, ledger, clock=clock, on_fill=self._on_fill,
            max_consecutive_errors=config.risk.max_consecutive_errors,
        )
        self.ledger = ledger
        self.reconciler = self._make_reconciler(ledger)
        self.feed = LiveBarFeed(rest, self.symbols, strategy.timeframe, clock=clock)
        assert toss.tokens is not None
        self.ws = WsClient(config.toss.ws_url, toss.tokens, connector=ws_connector)
        self.ws.add_handler(self._on_ws)
        self.ws.on_connected = self._on_ws_connected
        self.day: date | None = None
        self.day_start_equity: Decimal | None = None
        self.bars_seen = 0
        self.session_fills: list[Fill] = []
        self.errors = 0
        # 운영 상태
        self.started_at = clock()
        self.last_step: datetime | None = None
        self.last_reconcile: ReconcileReport | None = None
        self._last_mismatches: list[str] = []
        self._kill_seen = False
        self._market_open = False
        self._open_since: datetime | None = None
        self._stale_alerted = False
        self._report_day: date | None = None
        self._flatten_day: date | None = None

    # ── 실거래가 바꾸는 부분 ──────────────────────────────
    def _make_broker(
        self, config: AppConfig, broker_pf: Portfolio, currency: str, clock: Callable[[], datetime]
    ) -> Broker:
        c = config.backtest.costs_for(currency)
        self.paper = PaperBroker(
            broker_pf, CostModel(c.commission_rate, c.sell_tax_rate, c.slippage_bps), session=self.session, clock=clock
        )
        return self.paper

    def _make_reconciler(self, ledger: Portfolio) -> Reconciler:
        return Reconciler(self.broker, ledger, self.kill, self.symbols)

    async def _on_price(self, symbol: str, price: Decimal, ts: datetime) -> None:
        """새 가격 → 페이퍼 브로커 가상 체결."""
        await self.paper.on_price(symbol, price, ts)

    async def prepare_order(self, req: OrderRequest, price: Decimal) -> OrderRequest | None:
        """sizing 결과를 브로커에 낼 모양으로 (페이퍼는 그대로)."""
        return req

    def subscriptions(self) -> dict[str, list[str]]:
        return {f"trade:{market_of(self.symbols[0])}": list(self.symbols)}

    async def _sync_orders(self) -> None:
        """매 주기 대사 전에 주문 상태를 맞춘다 (페이퍼는 할 일 없음)."""

    # ── 출력·알림 ─────────────────────────────────────────
    def say(self, text: str, *, alert: bool = True) -> None:
        """콘솔에 쓰고 (alert 면) 알림도 보낸다."""
        self.out(text)
        if alert:
            self.notifier.notify(text)

    def _day_start(self, now: datetime) -> datetime:
        return datetime.combine(market_date(self.symbols[0], now), time(0), tzinfo=self.tz)

    # ── 이벤트 ────────────────────────────────────────────
    async def _on_ws(self, topic: str, data: dict) -> None:
        if not topic.startswith("trade:"):
            return
        t = parse_trade(topic, data)
        if t.symbol not in self.symbols:
            return
        self.ctx.update_price(t.symbol, t.price, t.ts)
        self.ctx.ticks += 1
        await self._on_price(t.symbol, t.price, t.ts)

    async def _on_ws_connected(self, reconnect: bool) -> None:
        if reconnect:
            log.info("웹소켓 재연결 → 주문 상태 재동기화")
            await self.oms.resync()

    def _on_fill(self, fill: Fill) -> None:
        self.session_fills.append(fill)
        self.say(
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
            self.say(f"[신호] {sig.symbol} {sig.reason} → 현재가가 없어 주문 안 함")
            return
        req = order_for_signal(
            sig, equity=self.ctx.equity, price=price, current_qty=self.broker_pf.position_qty(sig.symbol)
        )
        if req is None:
            return
        if req.side == "BUY" and await self._intraday_phase(self._clock()) != "normal":
            self.say(f"[신호] {sig.symbol} {sig.reason} → 장 마감이 가까워 신규 매수 안 함 (당일 청산)", alert=False)
            return
        req = await self.prepare_order(req, price)
        if req is None:
            return
        o = await self.oms.submit(req, self.snapshot())
        head = f"[신호] {sig.symbol} {sig.reason} → {req.side} {req.quantity.normalize():f}주"
        if req.limit_price is not None:
            head += f" 지정가 {_money(req.limit_price, self.currency)}"
        if o is None:
            self.say(f"{head} 주문 안 함: {self.oms.last_rejection}")
        else:
            self.say(f"{head} 주문 {o.client_order_id} ({o.status}{' - ' + o.error if o.error else ''})")
        await self._check_kill()

    async def on_bars(self, bars: list[Bar]) -> None:
        for bar in bars:
            self.bars_seen += 1
            self.ctx.add_bar(bar)
            self.ctx.update_price(bar.symbol, bar.close, bar.ts)
            await self._on_price(bar.symbol, bar.close, bar.ts)
            for sig in self.strategy.on_bar(bar, self.ctx):
                await self.handle_signal(sig)
            qty = self.broker_pf.position_qty(bar.symbol)
            self.out(
                f"[봉] {_fmt(bar.ts)} {bar.symbol} 종가 {_money(bar.close, self.currency)} | "
                f"자산 {_money(self.ctx.equity, self.currency)} 현금 {_money(self.broker_pf.cash, self.currency)} "
                f"보유 {qty.normalize():f}"
            )

    # ── 당일 청산 ─────────────────────────────────────────
    async def _intraday_phase(self, now: datetime) -> str:
        spec = self.strategy.intraday
        if not spec.flatten:
            return "normal"
        return spec.phase(now, await self.session.regular_close(self.symbols[0], now))

    async def flatten_if_due(self, now: datetime) -> None:
        """청산 구간이면 미체결 매수를 취소하고 보유 전량을 판다."""
        if await self._intraday_phase(now) != "flatten" or not await self._any_open(now):
            return
        today = market_date(self.symbols[0], now)
        if self._flatten_day != today:
            self._flatten_day = today
            self.say(
                f"[당일 청산] 장 마감 {self.strategy.intraday.flatten_minutes}분 전 → 신규 매수 중단, 보유 전량 매도"
            )
        for o in list(self.oms.open.values()):
            if o.side == "BUY":
                await self.oms.cancel(o)
        for sym in self.symbols:
            qty = self.broker_pf.position_qty(sym)
            if qty <= 0:
                continue
            selling = [o for o in self.oms.open_orders(sym) if o.side == "SELL"]
            if selling and all(now - o.created_at < timedelta(minutes=2) for o in selling):
                continue  # 방금 낸 청산 주문이 아직 체결 대기 중
            price = self.ctx.prices.get(sym)
            if price is None:
                self.say(f"[당일 청산] {sym} 현재가가 없어 매도 못 함")
                continue
            req: OrderRequest | None = OrderRequest(sym, "SELL", qty, reason="당일 청산", liquidation=True)
            assert req is not None
            req = await self.prepare_order(req, price)
            if req is None:
                continue
            o = await self.oms.submit(req, self.snapshot())
            head = f"[당일 청산] {sym} SELL {req.quantity.normalize():f}주"
            if o is None:
                self.say(f"{head} 주문 안 함: {self.oms.last_rejection}")
            else:
                self.say(f"{head} 주문 {o.client_order_id} ({o.status}{' - ' + o.error if o.error else ''})")
        await self._check_kill()

    # ── 운영 점검 ─────────────────────────────────────────
    async def _check_kill(self) -> None:
        """킬스위치 상태가 바뀌었으면 알리고, 켜졌으면 미체결을 취소한다 (파일·명령·자동 모두)."""
        active = self.kill.active
        if active and not self._kill_seen:
            self._kill_seen = True
            msg = (
                f"⚠ 킬스위치 작동: {self.kill.reason()}\n신규 주문을 모두 막았습니다. "
                f"원인 확인 후 /resume 또는 {self.kill.path} 삭제로 해제"
            )
            if self.config.ops.cancel_open_on_kill and self.oms.open:
                n = len(self.oms.open)
                await self.oms.cancel_all()
                msg += f"\n미체결 {n}건 취소 요청 (남은 미체결 {len(self.oms.open)}건)"
            self.say(msg)
        elif not active and self._kill_seen:
            self._kill_seen = False
            self.say("킬스위치 해제됨 → 주문 재개")

    async def _any_open(self, now: datetime) -> bool:
        for s in self.symbols:
            if await self.session.is_open(s, now):
                return True
        return False

    async def _check_session(self, now: datetime) -> None:
        """장 열림/닫힘 전환: 닫히는 순간 일일 리포트, 열려 있는 동안 봉 끊김 감시."""
        if await self._any_open(now):
            if not self._market_open:
                self._market_open = True
                self._open_since = now
                self._stale_alerted = False
            self._check_stale(now)
        elif self._market_open:
            self._market_open = False
            self._open_since = None
            await self.close_day(now)

    def _check_stale(self, now: datetime) -> None:
        tf = self.strategy.timeframe
        if tf.minutes is None:
            return  # 일봉은 장중에 새 봉이 없는 게 정상
        limit = timedelta(minutes=self.config.ops.stale_bar_minutes + tf.minutes)
        ref = max(t for t in (self.feed.last_bar_ts, self._open_since) if t is not None)
        if now - ref > limit:
            if not self._stale_alerted:
                self._stale_alerted = True
                self.say(
                    f"⚠ 장중인데 {int((now - ref).total_seconds() // 60)}분째 새 봉이 없습니다 "
                    f"(마지막 봉 {_fmt(self.feed.last_bar_ts)})"
                )
        elif self._stale_alerted:
            self._stale_alerted = False
            self.say(f"봉 수신 재개 (마지막 봉 {_fmt(self.feed.last_bar_ts)})")

    def _heartbeat(self, now: datetime) -> None:
        path = self.config.heartbeat_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{now.isoformat()}\n", encoding="utf-8")
        except OSError as e:
            log.warning("heartbeat 기록 실패: %s", e)

    # ── 리포트 ────────────────────────────────────────────
    def daily_result(self, now: datetime) -> DailyResult:
        day = market_date(self.symbols[0], now)
        return build_daily(
            broker=self.broker.name,
            strategy=self.strategy.name,
            day=day,
            tz=self.tz,
            portfolio=self.broker_pf,
            prices=self.ctx.prices,
            start_equity=self.day_start_equity if self.day == day else None,
            orders=self.store.count_since(self.broker.name, self.strategy.name, self._day_start(now)),
        )

    def _kill_reason(self) -> str | None:
        return self.kill.reason() if self.kill.active else None

    async def close_day(self, now: datetime) -> None:
        """장 마감 처리: 일일 결과 저장·알림, DB 백업. 같은 날 두 번 하지 않는다."""
        r = self.daily_result(now)
        if self._report_day == r.day:
            return
        self._report_day = r.day
        self.store.save_daily(r, now)
        self.say(format_daily(r, self.broker_pf, self.ctx.prices, kill_reason=self._kill_reason()))
        keep = self.config.ops.backup_keep
        if keep:
            try:
                path = backup(self.store.conn, self.config.backup_dir, f"{r.day:%Y%m%d}", keep=keep)
                self.out(f"DB 백업: {path}")
            except (sqlite3.Error, OSError) as e:
                self.say(f"[오류] DB 백업 실패: {e}")

    # ── 명령 ──────────────────────────────────────────────
    async def handle_command(self, name: str, args: str) -> str:
        """텔레그램 명령. 돌려준 문자열이 답장이 된다 (빈 문자열이면 답장 없음)."""
        if name in ("start", "help"):
            return HELP
        if name == "status":
            return self.status_text()
        if name in ("positions", "pos"):
            return self.positions_text()
        if name == "report":
            r = self.daily_result(self._clock())
            return format_daily(r, self.broker_pf, self.ctx.prices, title="오늘 현황", kill_reason=self._kill_reason())
        if name == "stop":
            if self.kill.active:
                return f"이미 킬스위치가 작동 중입니다: {self.kill.reason()}"
            self.kill.trip(f"텔레그램 /stop: {args or '사유 없음'}")
            await self._check_kill()  # 작동 알림 + 미체결 취소
            return ""
        if name == "resume":
            prev = self.kill.clear()
            if prev is None:
                return "킬스위치가 이미 꺼져 있습니다"
            self._kill_seen = False
            self.say(f"킬스위치 해제 (/resume) → 주문 재개\n마지막 사유: {prev}")
            return ""
        return f"모르는 명령: /{name}\n\n{HELP}"

    def status_text(self) -> str:
        now = self._clock()
        cur = self.currency
        eq = self.ctx.equity
        lines = [f"[상태] {self.strategy.name} {self.label} ({self.strategy.timeframe}) {', '.join(self.symbols)}"]
        lines.append(
            f"가동 {_duration(now - self.started_at)} | 마지막 주기 {_fmt(self.last_step)} | "
            f"마지막 봉 {_fmt(self.feed.last_bar_ts)}"
        )
        ws = "연결됨" if self.ws.connected.is_set() else "끊김"
        lines.append(f"장 {'열림' if self._market_open else '닫힘'} | 웹소켓 {ws} (체결 틱 {self.ctx.ticks:,}건)")
        line = f"자산 {_money(eq, cur)}"
        if self.day_start_equity:
            change = eq - self.day_start_equity
            pct = float(change / self.day_start_equity) * 100
            line += f" (오늘 {'+' if change > 0 else ''}{_money(change, cur)}, {pct:+.2f}%)"
        lines.append(f"{line} | 현금 {_money(self.broker_pf.cash, cur)}")
        orders_today = self.store.count_since(self.broker.name, self.strategy.name, self._day_start(now))
        lines.append(
            f"오늘 주문 {orders_today}건 | 이번 실행 체결 {len(self.session_fills)}건 | "
            f"미체결 {len(self.oms.open)}건"
        )
        rec = self.last_reconcile
        lines.append("대사 " + ("-" if rec is None else "정상" if rec.ok else "불일치: " + "; ".join(rec.mismatches)))
        lines.append(f"킬스위치 {'작동 중: ' + self.kill.reason() if self.kill.active else '꺼짐'}")
        if self.errors:
            lines.append(f"시세 조회 연속 실패 {self.errors}회")
        return "\n".join(lines)

    def positions_text(self) -> str:
        cur = self.currency
        if not self.broker_pf.positions:
            return "보유 종목 없음"
        lines = ["[보유 종목]"]
        for sym, p in sorted(self.broker_pf.positions.items()):
            last = self.ctx.prices.get(sym, p.avg_price)
            pnl = (last - p.avg_price) * p.quantity
            pct = float((last - p.avg_price) / p.avg_price) * 100 if p.avg_price else 0.0
            lines.append(
                f"{sym} {p.quantity.normalize():f}주 평균 {_money(p.avg_price, cur)} 현재 {_money(last, cur)} "
                f"평가손익 {'+' if pnl > 0 else ''}{_money(pnl, cur)} ({pct:+.2f}%)"
            )
        return "\n".join(lines)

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
        await self.ws.set_subscriptions(self.subscriptions())
        self.strategy.on_start(self.ctx)
        now = self._clock()
        opened = [s for s in self.symbols if await self.session.is_open(s, now)]
        self._market_open = bool(opened)
        self._open_since = now if opened else None
        self.say(
            f"{self.label} 시작: {self.strategy.name} ({self.strategy.timeframe}) {', '.join(self.symbols)} | "
            f"자산 {_money(self.ctx.equity, self.currency)} | 과거 봉 {sum(len(v) for v in warm.values())}개 | "
            f"장 열림: {', '.join(opened) or '없음'}"
        )
        if self.kill.active:
            self._kill_seen = True
            self.say(
                f"⚠ 킬스위치 작동 중 → 신규 주문 안 함: {self.kill.reason()} "
                f"(/resume 또는 {self.kill.path} 삭제 시 해제)"
            )
        self._heartbeat(now)

    async def step(self) -> None:
        """한 주기: 새 봉 → 전략 → 주문, 대사, 운영 점검."""
        now = self._clock()
        self.last_step = now
        try:
            await self.guard.refresh_if_new_day(self.symbols)
            bars = await self.feed.poll()
        except TossError as e:
            self.errors += 1
            msg = f"[오류] 시세 조회 실패 ({self.errors}회 연속): {explain(e)}"
            self.say(msg, alert=self.errors == 1)  # 첫 실패만 알림 (계속되면 킬스위치로 알림)
            if self.errors >= self.config.risk.max_consecutive_errors and not self.kill.active:
                self.kill.trip(f"시세 조회 {self.errors}회 연속 실패: {e}")
            await self._check_kill()
            self._heartbeat(now)
            return
        if self.errors:
            self.say(f"[복구] 시세 조회 정상화 ({self.errors}회 실패 후)")
            self.errors = 0
        today = market_date(self.symbols[0], now)
        if today != self.day:
            self.day = today
            self.day_start_equity = self.ctx.equity
        await self.on_bars(bars)
        await self.flatten_if_due(now)
        try:
            await self._sync_orders()
            report = await self.reconciler.run()
        except TossError as e:  # 실거래: 잔고·주문 조회 실패. 다음 주기에 다시 한다
            self.say(f"[오류] 주문·잔고 조회 실패: {explain(e)}", alert=self.last_reconcile is not None)
            self.last_reconcile = None
        else:
            self.last_reconcile = report
            if not report.ok:
                text = "[대사 불일치] " + "; ".join(report.mismatches)
                self.say(text, alert=report.mismatches != self._last_mismatches)  # 같은 불일치는 한 번만 알림
            self._last_mismatches = report.mismatches
        await self._check_kill()
        await self._check_session(now)
        self._heartbeat(now)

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
        lines = [
            f"{self.label} 종료: 봉 {self.bars_seen}개, 체결 틱 {self.ctx.ticks}건, 주문 {self.oms.submitted}건, "
            f"체결 {len(self.session_fills)}건",
            f"  자산 {_money(eq, cur)} (초기 대비 {float(ret) * 100:+.2f}%), 현금 {_money(self.broker_pf.cash, cur)}, "
            f"실현손익 {_money(self.broker_pf.realized_pnl, cur)}",
        ]
        for sym, p in self.broker_pf.positions.items():
            last = self.ctx.prices.get(sym, p.avg_price)
            lines.append(
                f"  보유 {sym} {p.quantity.normalize():f}주 평균 {_money(p.avg_price, cur)} 현재 {_money(last, cur)}"
            )
        if self.oms.open:
            lines.append(f"  미체결 {len(self.oms.open)}건 (다음 실행 때 정리됨)")
        if self.kill.active:
            lines.append(f"  ⚠ 킬스위치 작동 중: {self.kill.reason()}")
        for line in lines:
            self.out(line)
        self.notifier.notify("\n".join(lines))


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
    notifier: Notifier | None = None,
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

        if notifier is None:
            notifier, status = build_notifier(config.notify, secrets)
            out(status)

        try:
            async with TossClient(
                config.toss, secrets, token_cache=config.token_cache_path, transport=transport, sleep=sleep
            ) as toss:
                runner = PaperRunner(
                    config, strategy, toss, store,
                    broker_pf=broker_pf, ledger=ledger, currency=currency,
                    out=out, clock=clock, sleep=sleep, ws_connector=ws_connector, notifier=notifier,
                )
                notifier.handler = runner.handle_command
                notifier.start()
                try:
                    await runner.run(minutes)
                except asyncio.CancelledError:
                    out("중지 요청을 받았습니다")
                except TossError as e:
                    runner.say(f"중단: {explain(e)}")
                    return 1
                finally:
                    runner.summary(account.initial_cash)
        finally:
            await notifier.aclose()  # 남은 알림(종료 요약 포함) 전송
    finally:
        conn.close()
    return 0
