"""실거래 실행기: `stockbot live <전략> --i-understand-real-money`. **실제 돈으로 주문한다.**

페이퍼 실행기(PaperRunner)와 같은 루프·리스크·OMS·운영 기능을 쓰고 다음만 다르다:
  - 브로커: TossBroker (토스 주문 생성·취소 API, 웹소켓 personal:order 로 체결 수신).
  - 시장가 신호 → '즉시 체결되는 지정가' (현재가 ± live.limit_slippage_bps, 호가 단위, 가격제한폭 안).
  - 장부: live.budget 을 초기 현금으로 한 봇 전용 장부 (DB 의 toss 체결 기록을 다시 쌓는다).
    계좌의 다른 돈·종목은 건드리지 않는다. 시작 시 봇 밖 보유 수량을 기준선으로 두고 대사에서 뺀다.
  - 한도: risk 와 live 중 작은 쪽 (1건 금액, 하루 주문 수). 1건 금액은 따로 정하지 않으면 예산과 같다.
    비율 한도(매수 1건·종목당)는 live 값(기본 100%)으로 바꾼다.
    종목 수 ≤ live.max_symbols.
  - 매 주기 열린 주문을 조회해 놓친 이벤트를 메운다. 같은 잔고 불일치가 연속 live.reconcile_confirm 번이면 킬스위치.

시작 조건: 설정 live.enabled: true 와 실행 옵션 --i-understand-real-money 둘 다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path

import httpx

from stockbot.app import PaperRunner
from stockbot.broker.base import Broker
from stockbot.broker.toss import ORDER_CHANNEL, TossBroker
from stockbot.check import Printer, _money, explain
from stockbot.clock import now_utc
from stockbot.config import AppConfig, ConfigError, Secrets
from stockbot.domain import ZERO, OrderRequest
from stockbot.execution.ticks import marketable_limit, round_to_tick
from stockbot.market import currency_of, market_of
from stockbot.notify import Notifier, build_notifier
from stockbot.oms.reconciler import Reconciler
from stockbot.portfolio import Portfolio
from stockbot.storage import connect
from stockbot.storage.orders import OrderStore
from stockbot.strategy import StrategyError, load_strategy
from stockbot.toss.client import TossClient
from stockbot.toss.errors import TossError
from stockbot.toss.ws import Connector, websockets_connector

log = logging.getLogger(__name__)

CONFIRM_FLAG = "--i-understand-real-money"


def live_risk_config(config: AppConfig, currency: str) -> AppConfig:
    """실거래용 risk 설정 사본.

    금액·횟수(1건 금액, 하루 주문 수)는 risk 와 live 중 작은 쪽. 비율(매수 1건, 종목당)은 live 값으로 바꾼다.
    """
    risk = config.risk
    live = config.live
    caps = dict(risk.max_order_value)
    live_cap = live.order_cap_for(currency)
    cur = caps.get(currency)
    caps[currency] = min(cur, live_cap) if cur is not None else live_cap
    capped = risk.model_copy(
        update={
            "max_order_value": caps,
            "max_orders_per_day": min(risk.max_orders_per_day, live.max_orders_per_day),
            "max_order_pct": live.max_order_pct,
            "max_position_pct": live.max_position_pct,
        }
    )
    return config.model_copy(update={"risk": capped})


class LiveRunner(PaperRunner):
    label = "실거래"

    # ── PaperRunner 확장 지점 ─────────────────────────────
    def _make_broker(
        self, config: AppConfig, broker_pf: Portfolio, currency: str, clock: Callable[[], datetime]
    ) -> Broker:
        self.toss_broker = TossBroker(self.toss.rest, currency=currency, clock=clock, sleep=self._sleep)
        return self.toss_broker

    def _make_reconciler(self, ledger: Portfolio) -> Reconciler:
        return Reconciler(
            self.broker, ledger, self.kill, self.symbols,
            check_cash=False, confirm_after=self.config.live.reconcile_confirm,
        )

    async def _on_price(self, symbol: str, price: Decimal, ts: datetime) -> None:
        return None  # 체결은 토스가 한다

    async def _on_ws(self, topic: str, data: dict) -> None:
        if topic.startswith(ORDER_CHANNEL + ":"):
            await self.toss_broker.on_ws(topic, data)
            return
        await super()._on_ws(topic, data)

    def subscriptions(self) -> dict[str, list[str]]:
        subs = super().subscriptions()
        seq = self.toss.rest.account_seq
        assert seq is not None  # run_live 에서 확인
        subs[ORDER_CHANNEL] = [str(seq)]
        return subs

    async def _sync_orders(self) -> None:
        if self.oms.open:
            await self.oms.resync()

    async def prepare_order(self, req: OrderRequest, price: Decimal) -> OrderRequest | None:
        qty = req.quantity.to_integral_value(rounding=ROUND_FLOOR)  # 지정가는 정수 주만
        if qty <= 0:
            self.say(f"[신호] {req.symbol} 주문 수량 {req.quantity} → 1주 미만이라 주문 안 함")
            return None
        if req.order_type == "MARKET":
            lower = upper = None
            if self.currency == "KRW":
                try:
                    pl = await self.toss.rest.price_limits(req.symbol)
                    lower, upper = pl.lower_limit_price, pl.upper_limit_price
                except TossError as e:
                    log.warning("가격제한폭 조회 실패 (호가 단위만 맞춤): %s", e)
            limit = marketable_limit(
                req.side, price, self.currency,
                slippage_bps=self.config.live.limit_slippage_bps, lower_limit=lower, upper_limit=upper,
            )
        else:
            assert req.limit_price is not None
            # 전략이 준 지정가는 덜 공격적인 쪽으로 (매수 내림, 매도 올림)
            limit = round_to_tick(req.limit_price, self.currency, up=req.side == "SELL")
        return dataclasses.replace(req, quantity=qty, order_type="LIMIT", limit_price=limit)

    # ── 시작 ──────────────────────────────────────────────
    async def start(self) -> None:
        await super().start()
        await self.set_baseline()

    async def set_baseline(self) -> None:
        """봇 밖에서 들고 있는 전략 종목 수량 = 브로커 수량 - 봇 장부 수량. 음수면 멈춘다."""
        positions = await self.broker.positions()
        baseline: dict[str, Decimal] = {}
        short: list[str] = []
        for sym in self.symbols:
            outside = positions.get(sym, ZERO) - self.ledger.position_qty(sym)
            if outside > 0:
                baseline[sym] = outside
            elif outside < 0:
                short.append(f"{sym} 계좌 {positions.get(sym, ZERO)} < 봇 장부 {self.ledger.position_qty(sym)}")
        self.reconciler.baseline = baseline
        if baseline:
            items = ", ".join(f"{s} {q.normalize():f}주" for s, q in baseline.items())
            self.say(f"봇 밖 보유분은 건드리지 않습니다: {items} (대사에서 제외)")
        if short:
            self.kill.trip("시작 시 계좌 수량이 봇 장부보다 적음: " + "; ".join(short))
            await self._check_kill()


async def run_live(
    config: AppConfig,
    secrets: Secrets,
    strategy_path: Path,
    *,
    confirmed: bool,
    minutes: float | None = None,
    out: Printer = print,
    transport: httpx.AsyncBaseTransport | None = None,
    ws_connector: Connector = websockets_connector,
    clock: Callable[[], datetime] = now_utc,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    notifier: Notifier | None = None,
) -> int:
    if not config.live.enabled:
        out("실거래가 꺼져 있습니다. config/settings.yaml 의 live.enabled 를 true 로 바꿔야 합니다 (실제 돈이 움직입니다)")
        return 2
    if not confirmed:
        out(f"실제 돈으로 주문합니다. 이해했다면 {CONFIRM_FLAG} 를 붙여 실행하세요")
        return 2
    try:
        strategy = load_strategy(strategy_path)
        secrets.require_credentials()
    except (StrategyError, ConfigError) as e:
        out(str(e))
        return 2
    if secrets.toss_account_seq is None:
        out("실거래에는 .env 의 TOSS_ACCOUNT_SEQ 가 필요합니다 (stockbot check 로 확인)")
        return 2
    if len({market_of(s) for s in strategy.symbols}) != 1:
        out("실거래는 한 시장(국내 또는 미국) 종목만 지원합니다")
        return 2
    if len(strategy.symbols) > config.live.max_symbols:
        out(f"실거래 종목 수 {len(strategy.symbols)}개가 한도 live.max_symbols={config.live.max_symbols} 를 넘습니다")
        return 2
    currency = currency_of(strategy.symbols[0])
    try:
        budget = config.live.budget_for(currency)
    except ConfigError as e:
        out(str(e))
        return 2
    config = live_risk_config(config, currency)

    conn = connect(config.db_path)
    try:
        store = OrderStore(conn)
        ledger = Portfolio(budget, currency)
        for f in store.load_fills(TossBroker.name, strategy.name):
            ledger.apply_fill(f)

        if notifier is None:
            notifier, status = build_notifier(config.notify, secrets)
            out(status)

        try:
            async with TossClient(
                config.toss, secrets, token_cache=config.token_cache_path, transport=transport, sleep=sleep
            ) as toss:
                try:
                    accounts = await toss.rest.accounts()
                    bp = await toss.rest.buying_power("USD" if currency == "USD" else "KRW")
                except TossError as e:
                    out(f"계좌 확인 실패: {explain(e)}")
                    return 1
                acct = next((a for a in accounts if a.account_seq == secrets.toss_account_seq), None)
                if acct is None:
                    out("TOSS_ACCOUNT_SEQ 에 해당하는 계좌가 없습니다 (stockbot check 로 확인)")
                    return 2
                cap = config.risk.max_order_value.get(currency, ZERO)
                out(
                    f"[실거래] 계좌 {acct.masked_no} | 봇 예산 {_money(budget, currency)} "
                    f"(봇 현금 {_money(ledger.cash, currency)}, 계좌 주문가능 {_money(bp.cash_buying_power, currency)}) | "
                    f"1건 ≤ {_money(cap, currency)}, 하루 ≤ {config.risk.max_orders_per_day}건, "
                    f"매수 1건 ≤ 예산의 {config.risk.max_order_pct:.0%}, 종목당 ≤ {config.risk.max_position_pct:.0%}"
                )
                if bp.cash_buying_power < min(ledger.cash, cap):
                    out("⚠ 계좌 주문가능 금액이 봇 현금보다 적습니다 — 매수 주문이 거부될 수 있습니다")

                runner = LiveRunner(
                    config, strategy, toss, store,
                    broker_pf=ledger, ledger=ledger, currency=currency,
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
                    runner.summary(budget)
        finally:
            await notifier.aclose()
    finally:
        conn.close()
    return 0
