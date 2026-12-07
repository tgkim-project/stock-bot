"""`stockbot check` — 토스 API 연결 점검.

조회 API 만 호출한다. 주문 생성·정정·취소는 절대 호출하지 않는다.
토큰은 data/token.json 캐시를 재사용하므로, 실행 중인 봇이 같은 캐시를 쓰면 토큰을 빼앗지 않는다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

import httpx

from stockbot.config import AppConfig, ConfigError, Secrets
from stockbot.toss.client import TossClient
from stockbot.toss.errors import (
    InvalidClientError,
    IpNotAllowedError,
    TokenRevokedError,
    TossError,
    TossNetworkError,
)
from stockbot.toss.http import AccountNotConfiguredError
from stockbot.toss.models import Holdings
from stockbot.toss.ratelimit import KST

Printer = Callable[[str], None]


@dataclass
class Reporter:
    out: Printer = print
    failures: int = 0
    lines: list[str] = field(default_factory=list)

    def _emit(self, status: str, name: str, detail: str) -> None:
        line = f"[{status:<4}] {name}" + (f" - {detail}" if detail else "")  # cp949 콘솔 호환 위해 ASCII 구분자
        self.lines.append(line)
        self.out(line)

    def ok(self, name: str, detail: str = "") -> None:
        self._emit("OK", name, detail)

    def fail(self, name: str, detail: str = "") -> None:
        self.failures += 1
        self._emit("FAIL", name, detail)

    def skip(self, name: str, detail: str = "") -> None:
        self._emit("SKIP", name, detail)

    def info(self, text: str) -> None:
        self.lines.append(text)
        self.out(text)

    @property
    def exit_code(self) -> int:
        return 1 if self.failures else 0


def explain(e: Exception) -> str:
    """예외를 사용자가 바로 조치할 수 있는 안내문으로 바꾼다."""
    if isinstance(e, IpNotAllowedError):
        return (
            "허용되지 않은 IP 입니다. 토스증권 WTS > 설정 > Open API > 허용 IP 관리에 "
            "이 PC(서버)의 공인 IP 를 등록하세요."
        )
    if isinstance(e, InvalidClientError):
        return (
            "client_id / client_secret 이 올바르지 않습니다. WTS 의 복사 버튼으로 다시 복사하고 "
            f"앞뒤 공백이 없는지 확인하세요. ({e.message})"
        )
    if isinstance(e, TokenRevokedError):
        return (
            "다른 곳에서 새 토큰을 발급해 이 토큰이 무효화됐습니다. 같은 client_id 로 실행 중인 "
            "다른 프로그램이 있는지 확인하세요."
        )
    if isinstance(e, AccountNotConfiguredError):
        return "TOSS_ACCOUNT_SEQ 가 설정되지 않았습니다."
    if isinstance(e, TossNetworkError):
        return f"{e.message} - 인터넷 연결과 방화벽을 확인하세요."
    return str(e)


def _money(value: Decimal, currency: str = "KRW") -> str:
    if currency == "KRW":
        return f"{value:,.0f} 원"
    return f"{value:,.2f} {currency}"  # 소수점 주식으로 6자리까지 오므로 표시만 2자리


def _holdings_summary(h: Holdings) -> str:
    """보유 종목 수(국내/해외)와 통화별 평가금액. 원화만 보여주면 미국 주식이 0원으로 보인다."""
    kr = sum(1 for i in h.items if i.market_country == "KR")
    us = sum(1 for i in h.items if i.market_country == "US")
    value = h.market_value.amount
    parts = []
    if value.krw or not value.usd:
        parts.append(_money(value.krw))
    if value.usd:
        parts.append(_money(value.usd, "USD"))
    return f"{len(h.items)}종목 (국내 {kr} / 해외 {us}), 평가금액 {' + '.join(parts)}"


def _rate_percent(rate: Decimal) -> str:
    return f"{(rate * 100).normalize():f}%"


async def run_check(
    config: AppConfig,
    secrets: Secrets,
    *,
    symbol: str = "005930",
    out: Printer = print,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    rep = Reporter(out=out)
    rep.info("토스증권 Open API 연결 점검 (조회 전용, 주문 없음)")

    try:
        secrets.require_credentials()
    except ConfigError as e:
        rep.fail("자격증명", str(e))
        return rep.exit_code
    rep.ok("설정", f"base_url={config.toss.base_url}, data_dir={config.data_dir}")

    async with TossClient(
        config.toss, secrets, token_cache=config.token_cache_path, transport=transport, sleep=sleep
    ) as toss:
        assert toss.tokens is not None
        rest = toss.rest

        # 1) 토큰
        try:
            await toss.tokens.get_token()
        except TossError as e:
            rep.fail("토큰 발급", explain(e))
            rep.skip("나머지 점검", "토큰이 없어 진행할 수 없습니다")
            return rep.exit_code
        token = toss.tokens.current
        if token is not None:
            left = token.seconds_left(datetime.now(timezone.utc))
            rep.ok("토큰", f"만료까지 {int(left // 3600)}시간 {int(left % 3600 // 60)}분")

        # 2) 계좌
        account_ok = False
        try:
            accounts = await rest.accounts()
            for a in accounts:
                rep.info(f"         accountSeq={a.account_seq}  {a.masked_no}  {a.account_type}")
            seq = rest.account_seq
            known = {a.account_seq: a for a in accounts}
            if not accounts:
                rep.fail("계좌", "조회된 계좌가 없습니다")
            elif seq is None:
                rep.fail("계좌 선택", "TOSS_ACCOUNT_SEQ 가 비어 있습니다. 위 목록의 accountSeq 를 .env 에 넣으세요.")
            elif seq not in known:
                rep.fail("계좌 선택", f"TOSS_ACCOUNT_SEQ={seq} 가 계좌 목록에 없습니다.")
            else:
                a = known[seq]
                rep.ok("계좌 선택", f"accountSeq={seq} ({a.masked_no}, {a.account_type})")
                account_ok = True
        except TossError as e:
            rep.fail("계좌 조회", explain(e))

        # 3) 장 운영 정보
        try:
            cal = await rest.market_calendar_kr()
            today = cal.today
            if today.is_open and today.integrated and today.integrated.regular_market:
                reg = today.integrated.regular_market
                rep.ok(
                    "장 운영 정보",
                    f"오늘({today.date}) 개장, 정규장 "
                    f"{reg.start_time.astimezone(KST):%H:%M}~{reg.end_time.astimezone(KST):%H:%M}",
                )
            else:
                rep.ok("장 운영 정보", f"오늘({today.date}) 휴장, 다음 영업일 {cal.next_business_day.date}")
        except TossError as e:
            rep.fail("장 운영 정보", explain(e))

        # 4) 시세
        try:
            prices = await rest.prices([symbol])
            if prices:
                p = prices[0]
                rep.ok("시세", f"{p.symbol} 현재가 {_money(p.last_price, p.currency)}")
            else:
                rep.fail("시세", f"{symbol} 시세가 비어 있습니다")
        except (TossError, ValueError) as e:
            rep.fail("시세", explain(e))

        # 5) 계좌 헤더가 필요한 조회
        if not account_ok:
            for name in ("보유 주식", "매수 가능 금액", "수수료"):
                rep.skip(name, "계좌가 선택되지 않아 건너뜁니다")
        else:
            try:
                rep.ok("보유 주식", _holdings_summary(await rest.holdings()))
            except TossError as e:
                rep.fail("보유 주식", explain(e))
            try:
                bp = await rest.buying_power("KRW")
                rep.ok("매수 가능 금액", _money(bp.cash_buying_power, bp.currency))
            except TossError as e:
                rep.fail("매수 가능 금액", explain(e))
            try:
                rates = await rest.commissions()
                kr = [c for c in rates if c.market_country == "KR"]
                detail = ", ".join(f"{c.market_country} {_rate_percent(c.commission_rate)}" for c in (kr or rates))
                rep.ok("수수료", detail or "조회 결과 없음")
            except TossError as e:
                rep.fail("수수료", explain(e))

        rep.skip("웹소켓", "M4 에서 추가 예정")

    rep.info("점검 완료: " + ("문제 없음" if rep.exit_code == 0 else f"실패 {rep.failures}건"))
    return rep.exit_code
