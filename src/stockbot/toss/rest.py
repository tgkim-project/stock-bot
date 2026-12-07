"""토스 REST API 래퍼 (M1: 조회 전용).

주문 생성·정정·취소, 조건주문은 OMS 와 함께 M4/M6 에서 추가한다.
각 메서드의 group 은 공식 문서의 Rate Limits Group 이다.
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
    Holdings,
    KrMarketCalendar,
    Order,
    OrderPage,
    Price,
    PriceLimits,
    StockInfo,
    StockWarning,
)

_SYMBOL_RE = re.compile(r"^[A-Za-z0-9.\-]+$")
MAX_SYMBOLS = 200
MAX_CANDLES = 200

_accounts = TypeAdapter(list[Account])
_commissions = TypeAdapter(list[Commission])
_prices = TypeAdapter(list[Price])
_stocks = TypeAdapter(list[StockInfo])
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
