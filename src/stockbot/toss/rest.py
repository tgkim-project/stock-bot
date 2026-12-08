"""토스 REST API 래퍼.

조회 API (M1, M7 시장 데이터) + 주문 생성·취소 (M6). 정정·조건주문은 쓰지 않는다.
각 메서드의 group 은 공식 문서의 Rate Limits Group 이다.

**주문 생성·취소는 실제 돈이 움직인다.** 이 메서드는 TossBroker(실거래 모드)만 부른다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from urllib.parse import quote

from pydantic import TypeAdapter

from stockbot.toss.http import TossHttpClient
from stockbot.toss.models import (
    Account,
    BuyingPower,
    CandlePage,
    Commission,
    DailySeriesPage,
    Holdings,
    IndexCandlePage,
    KrMarketCalendar,
    Order,
    OrderAck,
    OrderPage,
    Price,
    PriceLimits,
    RankingPage,
    ListedStock,
    StockInfo,
    StockWarning,
)

_SYMBOL_RE = re.compile(r"^[A-Za-z0-9.\-]+$")
_CLIENT_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,36}$")
MAX_SYMBOLS = 200
MAX_CANDLES = 200
MAX_DAILY_RECORDS = 100
INDEX_SYMBOLS = ("KOSPI", "KOSDAQ")
LISTING_MARKETS = ("KOSPI", "KOSDAQ", "NYSE", "NASDAQ", "AMEX", "KR_ETC", "US_ETC")
RANKING_TYPES = (
    "MARKET_TRADING_AMOUNT", "MARKET_TRADING_VOLUME", "TOP_GAINERS", "TOP_LOSERS",
    "TOSS_SECURITIES_TRADING_AMOUNT", "TOSS_SECURITIES_TRADING_VOLUME",
)
RANKING_DURATIONS = ("realtime", "1d", "1w", "1mo", "3mo", "6mo", "1y")

_accounts = TypeAdapter(list[Account])
_commissions = TypeAdapter(list[Commission])
_prices = TypeAdapter(list[Price])
_stocks = TypeAdapter(list[StockInfo])
_listed = TypeAdapter(list[ListedStock])
_warnings = TypeAdapter(list[StockWarning])


def _check_symbol(symbol: str) -> str:
    if not symbol or not _SYMBOL_RE.match(symbol):
        raise ValueError(f"잘못된 종목 심볼: {symbol!r}")
    return symbol


def _join_symbols(symbols: Sequence[str]) -> str:
    if isinstance(symbols, str):
        symbols = [symbols]
    if not symbols:
        raise ValueError("종목 심볼이 비어 있습니다")
    if len(symbols) > MAX_SYMBOLS:
        raise ValueError(f"한 번에 최대 {MAX_SYMBOLS}개 종목까지 조회할 수 있습니다")
    return ",".join(_check_symbol(s) for s in symbols)


def _iso(value: datetime | date | str | None) -> str | None:
    if value is None or isinstance(value, str):
        return value
    return value.isoformat()


class TossRestClient:
    def __init__(self, http: TossHttpClient) -> None:
        self._http = http

    @property
    def account_seq(self) -> int | None:
        return self._http.account_seq

    # ---- 계좌·자산 ---------------------------------------------------------

    async def accounts(self) -> list[Account]:
        data = await self._http.get("/api/v1/accounts", group="ACCOUNT")
        return _accounts.validate_python(data)

    async def holdings(self, symbol: str | None = None) -> Holdings:
        params = {"symbol": _check_symbol(symbol) if symbol else None}
        data = await self._http.get("/api/v1/holdings", group="ASSET", params=params, account=True)
        return Holdings.model_validate(data)

    # ---- 주문 가능 정보 ------------------------------------------------------

    async def buying_power(self, currency: Literal["KRW", "USD"] = "KRW") -> BuyingPower:
        data = await self._http.get(
            "/api/v1/buying-power", group="ORDER_INFO", params={"currency": currency}, account=True
        )
        return BuyingPower.model_validate(data)

    async def sellable_quantity(self, symbol: str) -> Decimal:
        data = await self._http.get(
            "/api/v1/sellable-quantity",
            group="ORDER_INFO",
            params={"symbol": _check_symbol(symbol)},
            account=True,
        )
        return Decimal(str(data["sellableQuantity"]))

    async def commissions(self) -> list[Commission]:
        data = await self._http.get("/api/v1/commissions", group="ORDER_INFO", account=True)
        return _commissions.validate_python(data)

    # ---- 시세·종목 -----------------------------------------------------------

    async def prices(self, symbols: Sequence[str]) -> list[Price]:
        data = await self._http.get(
            "/api/v1/prices", group="MARKET_DATA", params={"symbols": _join_symbols(symbols)}
        )
        return _prices.validate_python(data)

    async def stocks(self, symbols: Sequence[str]) -> list[StockInfo]:
        data = await self._http.get(
            "/api/v1/stocks", group="STOCK", params={"symbols": _join_symbols(symbols)}
        )
        return _stocks.validate_python(data)

    async def stocks_all(
        self,
        market: str,
        *,
        status: str = "ACTIVE",
        security_type: str | None = None,
        common_share: bool | None = None,
    ) -> list[ListedStock]:
        """마켓 전체 상장 종목 목록 (한 번에 다 옴, 하루 1회면 충분)."""
        if market not in LISTING_MARKETS:
            raise ValueError(f"마켓은 {LISTING_MARKETS} 중 하나")
        if status not in ("SCHEDULED", "ACTIVE", "DELISTED"):
            raise ValueError("status 는 SCHEDULED, ACTIVE, DELISTED 중 하나")
        params: dict[str, str] = {"market": market, "status": status}
        if security_type is not None:
            params["securityType"] = security_type
        if common_share is not None:
            params["commonShare"] = "true" if common_share else "false"
        data = await self._http.get("/api/v1/stocks/all", group="STOCK_ALL", params=params)
        return _listed.validate_python(data)

    async def stock_warnings(self, symbol: str) -> list[StockWarning]:
        path = f"/api/v1/stocks/{quote(_check_symbol(symbol), safe='')}/warnings"
        data = await self._http.get(path, group="STOCK")
        return _warnings.validate_python(data)

    async def price_limits(self, symbol: str) -> PriceLimits:
        data = await self._http.get(
            "/api/v1/price-limits", group="MARKET_DATA", params={"symbol": _check_symbol(symbol)}
        )
        return PriceLimits.model_validate(data)

    async def candles(
        self,
        symbol: str,
        interval: Literal["1m", "1d"],
        *,
        count: int = 100,
        before: datetime | str | None = None,
        adjusted: bool = True,
    ) -> CandlePage:
        if interval not in ("1m", "1d"):
            raise ValueError("interval 은 '1m' 또는 '1d' 만 지원합니다 (다른 주기는 리샘플링)")
        if not 1 <= count <= MAX_CANDLES:
            raise ValueError(f"count 는 1~{MAX_CANDLES} 범위여야 합니다")
        params = {
            "symbol": _check_symbol(symbol),
            "interval": interval,
            "count": count,
            "before": _iso(before),
            "adjusted": "true" if adjusted else "false",
        }
        data = await self._http.get("/api/v1/candles", group="MARKET_DATA_CHART", params=params)
        return CandlePage.model_validate(data)

    # ---- 모델 학습용 시장 데이터 (M7, 조회만) -----------------------------------

    async def index_candles(
        self, symbol: str, interval: Literal["1m", "1d"], *, count: int = MAX_CANDLES, before: datetime | str | None = None
    ) -> IndexCandlePage:
        """지수 캔들 (KOSPI·KOSDAQ). 최신순. timestamp 는 봉 시작 시각."""
        if symbol not in INDEX_SYMBOLS:
            raise ValueError(f"지수는 {INDEX_SYMBOLS} 만 지원합니다: {symbol!r}")
        if interval not in ("1m", "1d"):
            raise ValueError("interval 은 '1m' 또는 '1d' 만 지원합니다")
        if not 1 <= count <= MAX_CANDLES:
            raise ValueError(f"count 는 1~{MAX_CANDLES} 범위여야 합니다")
        params = {"interval": interval, "count": count, "before": _iso(before)}
        data = await self._http.get(
            f"/api/v1/market-indicators/{symbol}/candles", group="MARKET_INDICATOR_CHART", params=params
        )
        return IndexCandlePage.model_validate(data)

    async def _daily_series(self, path: str, group: str, count: int, until: date | None, **extra) -> DailySeriesPage:
        if not 1 <= count <= MAX_DAILY_RECORDS:
            raise ValueError(f"count 는 1~{MAX_DAILY_RECORDS} 범위여야 합니다")
        data = await self._http.get(path, group=group, params={**extra, "count": count, "until": _iso(until)})
        return DailySeriesPage.model_validate(data)

    async def stock_investor_trading(
        self, symbol: str, *, count: int = MAX_DAILY_RECORDS, until: date | None = None
    ) -> DailySeriesPage:
        """국내 종목 투자자별 매매동향 (일별 거래량, 최신순). 당일 기록은 저녁까지 잠정치."""
        path = f"/api/v1/stocks/{quote(_check_symbol(symbol), safe='')}/investor-trading"
        return await self._daily_series(path, "STOCK_TRADING_TREND", count, until)

    async def program_trades(
        self, symbol: str, *, count: int = MAX_DAILY_RECORDS, until: date | None = None
    ) -> DailySeriesPage:
        """국내 종목 프로그램매매 (일별 차익·비차익 거래량, 최신순)."""
        path = f"/api/v1/stocks/{quote(_check_symbol(symbol), safe='')}/program-trades"
        return await self._daily_series(path, "STOCK_TRADING_TREND", count, until)

    async def market_investor_trading(
        self, symbol: str, *, interval: str = "1d", count: int = MAX_DAILY_RECORDS, until: date | None = None
    ) -> DailySeriesPage:
        """코스피·코스닥 투자자별 매매대금 (최신순)."""
        if symbol not in INDEX_SYMBOLS:
            raise ValueError(f"지수는 {INDEX_SYMBOLS} 만 지원합니다: {symbol!r}")
        if interval not in ("1d", "1w", "1mo", "1y"):
            raise ValueError("interval 은 1d / 1w / 1mo / 1y 중 하나")
        path = f"/api/v1/market-indicators/{symbol}/investor-trading"
        return await self._daily_series(path, "MARKET_INDICATOR", count, until, interval=interval)

    async def rankings(
        self,
        ranking_type: str,
        *,
        market: Literal["KR", "US"] = "KR",
        duration: str = "1d",
        count: int = 100,
        exclude_caution: bool = False,
    ) -> RankingPage:
        if ranking_type not in RANKING_TYPES:
            raise ValueError(f"랭킹 종류는 {RANKING_TYPES} 중 하나")
        if duration not in RANKING_DURATIONS:
            raise ValueError(f"기간은 {RANKING_DURATIONS} 중 하나")
        if duration == "realtime" and ranking_type in ("TOP_GAINERS", "TOP_LOSERS"):
            raise ValueError("상승·하락률 랭킹은 realtime 을 지원하지 않습니다")
        if not 1 <= count <= 100:
            raise ValueError("count 는 1~100 범위여야 합니다")
        params = {
            "type": ranking_type, "marketCountry": market, "duration": duration, "count": count,
            "excludeInvestmentCaution": "true" if exclude_caution else "false",
        }
        data = await self._http.get("/api/v1/rankings", group="RANKING", params=params)
        return RankingPage.model_validate(data)

    # ---- 장 운영 정보 ---------------------------------------------------------

    async def market_calendar_kr(self, on: date | None = None) -> KrMarketCalendar:
        data = await self._http.get(
            "/api/v1/market-calendar/KR", group="MARKET_INFO", params={"date": _iso(on)}
        )
        return KrMarketCalendar.model_validate(data)

    # ---- 주문 조회 (읽기 전용) -------------------------------------------------

    async def orders(
        self,
        status: Literal["OPEN", "CLOSED"],
        *,
        symbol: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> OrderPage:
        if not 1 <= limit <= 100:
            raise ValueError("limit 은 1~100 범위여야 합니다")
        params = {
            "status": status,
            "symbol": _check_symbol(symbol) if symbol else None,
            "from": _iso(from_date),
            "to": _iso(to_date),
            "cursor": cursor,
            "limit": limit,
        }
        data = await self._http.get("/api/v1/orders", group="ORDER_HISTORY", params=params, account=True)
        return OrderPage.model_validate(data)

    async def order(self, order_id: str) -> Order:
        if not order_id:
            raise ValueError("order_id 가 비어 있습니다")
        path = f"/api/v1/orders/{quote(order_id, safe='')}"
        data = await self._http.get(path, group="ORDER_HISTORY", account=True)
        return Order.model_validate(data)

    # ---- 주문 생성·취소 (실거래) ------------------------------------------------

    async def create_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: Literal["BUY", "SELL"],
        order_type: Literal["LIMIT", "MARKET"],
        quantity: Decimal,
        price: Decimal | None = None,
        time_in_force: Literal["DAY"] = "DAY",
    ) -> OrderAck:
        """주문 생성. clientOrderId 가 멱등키라 5xx·네트워크 오류는 같은 본문으로 재전송한다 (10분 안).

        1억 원 이상 주문(confirmHighValueOrder)은 보내지 않는다 — 리스크 한도가 그 아래로 막는다.
        """
        if not _CLIENT_ORDER_ID_RE.match(client_order_id):
            raise ValueError(f"clientOrderId 형식 오류: {client_order_id!r}")
        if side not in ("BUY", "SELL") or order_type not in ("LIMIT", "MARKET"):
            raise ValueError(f"주문 방향/유형 오류: {side} {order_type}")
        if quantity <= 0:
            raise ValueError(f"주문 수량은 양수여야 합니다: {quantity}")
        if (order_type == "LIMIT") != (price is not None):
            raise ValueError("지정가(LIMIT)는 price 가 필수, 시장가(MARKET)는 price 를 보내면 안 됩니다")
        if price is not None and price <= 0:
            raise ValueError(f"주문 가격은 양수여야 합니다: {price}")
        body: dict[str, object] = {
            "clientOrderId": client_order_id,
            "symbol": _check_symbol(symbol),
            "side": side,
            "orderType": order_type,
            "timeInForce": time_in_force,
            "quantity": _decimal_str(quantity),
        }
        if price is not None:
            body["price"] = _decimal_str(price)
        data = await self._http.request(
            "POST", "/api/v1/orders", group="ORDER", json=body, account=True, retry_unsafe=True
        )
        return OrderAck.model_validate(data)

    async def cancel_order(self, order_id: str) -> str:
        """주문 취소 요청. 취소 주문의 새 orderId 를 돌려준다 (원주문 orderId 와 다름).

        멱등키가 없으므로 재전송하지 않는다 (결과를 모르면 주문 조회로 확인).
        """
        if not order_id:
            raise ValueError("order_id 가 비어 있습니다")
        path = f"/api/v1/orders/{quote(order_id, safe='')}/cancel"
        data = await self._http.request("POST", path, group="ORDER", json={}, account=True)
        return str(data["orderId"])


def _decimal_str(value: Decimal) -> str:
    """API 가 받는 십진 문자열 (지수 표기 없이, 불필요한 0 없이)."""
    text = f"{value.normalize():f}"
    return text
