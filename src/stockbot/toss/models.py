"""토스 API 응답 모델.

- API 필드는 camelCase, 파이썬 속성은 snake_case (alias 자동 변환).
- 금액·수량·비율은 API 가 문자열 decimal 로 주므로 Decimal 로 받는다. float 금지.
- enum 성격 필드도 str 로 받는다. 토스가 값을 추가해도 봇이 죽지 않게.
- 모르는 필드는 무시한다.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore", frozen=True)


# ---- 인증 -----------------------------------------------------------------


class TokenResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    access_token: str
    token_type: str
    expires_in: int


# ---- 계좌·자산 -------------------------------------------------------------


class Account(ApiModel):
    account_no: str
    account_seq: int
    account_type: str  # BROKERAGE, OVERSEAS_DERIVATIVES, PENSION_SAVINGS, RESHORING_INVESTMENT

    @property
    def masked_no(self) -> str:
        """로그·화면 출력용. 끝 4자리만 남긴다."""
        tail = self.account_no[-4:]
        return "*" * max(0, len(self.account_no) - 4) + tail


class MoneyByCurrency(ApiModel):
    krw: Decimal
    usd: Decimal | None = None


class SummaryValue(ApiModel):
    amount: MoneyByCurrency
    amount_after_cost: MoneyByCurrency


class SummaryProfitLoss(ApiModel):
    amount: MoneyByCurrency
    amount_after_cost: MoneyByCurrency
    rate: Decimal
    rate_after_cost: Decimal


class SummaryDailyProfitLoss(ApiModel):
    amount: MoneyByCurrency
    rate: Decimal


class ItemMarketValue(ApiModel):
    purchase_amount: Decimal
    amount: Decimal
    amount_after_cost: Decimal


class ItemProfitLoss(ApiModel):
    amount: Decimal
    amount_after_cost: Decimal
    rate: Decimal
    rate_after_cost: Decimal


class ItemDailyProfitLoss(ApiModel):
    amount: Decimal
    rate: Decimal


class ItemCost(ApiModel):
    commission: Decimal
    tax: Decimal | None = None


class HoldingItem(ApiModel):
    symbol: str
    name: str
    market_country: str  # KR, US
    currency: str  # KRW, USD
    quantity: Decimal
    last_price: Decimal
    average_purchase_price: Decimal
    market_value: ItemMarketValue
    profit_loss: ItemProfitLoss
    daily_profit_loss: ItemDailyProfitLoss
    cost: ItemCost


class Holdings(ApiModel):
    total_purchase_amount: MoneyByCurrency
    market_value: SummaryValue
    profit_loss: SummaryProfitLoss
    daily_profit_loss: SummaryDailyProfitLoss
    items: list[HoldingItem]


# ---- 주문 가능 정보 ---------------------------------------------------------


class BuyingPower(ApiModel):
    currency: str
    cash_buying_power: Decimal


class Commission(ApiModel):
    market_country: str
    commission_rate: Decimal  # 소수 비율. 0.00015 = 0.015%
    start_date: date | None = None
    end_date: date | None = None


# ---- 시세·종목 -------------------------------------------------------------


class Price(ApiModel):
    symbol: str
    timestamp: datetime | None = None
    last_price: Decimal
    currency: str


class KoreanMarketDetail(ApiModel):
    liquidation_trading: bool
    nxt_supported: bool
    krx_trading_suspended: bool
    nxt_trading_suspended: bool | None = None


class ListedStock(ApiModel):
    """GET /api/v1/stocks/all 한 줄 (마켓별 상장 종목 목록)."""

    symbol: str
    name: str
    security_type: str
    is_common_share: bool
    isin_code: str | None = None


class StockInfo(ApiModel):
    symbol: str
    name: str
    english_name: str
    isin_code: str
    market: str  # KOSPI, KOSDAQ, NYSE, NASDAQ, AMEX, KR_ETC, US_ETC
    security_type: str
    is_common_share: bool
    status: str  # SCHEDULED, ACTIVE, DELISTED
    currency: str
    list_date: date | None = None
    delist_date: date | None = None
    shares_outstanding: Decimal
    leverage_factor: Decimal | None = None
    korean_market_detail: KoreanMarketDetail | None = None

    @property
    def trading_suspended(self) -> bool:
        d = self.korean_market_detail
        if d is None:
            return False
        return d.krx_trading_suspended or bool(d.nxt_trading_suspended)


class StockWarning(ApiModel):
    warning_type: str  # LIQUIDATION_TRADING, OVERHEATED, INVESTMENT_WARNING, INVESTMENT_RISK, VI_* ...
    exchange: str | None = None
    start_date: date | None = None
    end_date: date | None = None


class PriceLimits(ApiModel):
    timestamp: datetime | None = None
    upper_limit_price: Decimal
    lower_limit_price: Decimal
    currency: str


class Candle(ApiModel):
    timestamp: datetime  # 1m: 봉 종료 시각, 1d: 거래일 현지 자정(KST 표기)
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    volume: Decimal
    currency: str


class CandlePage(ApiModel):
    candles: list[Candle]
    next_before: datetime | None = None


# ---- 장 운영 정보 -----------------------------------------------------------


class MarketSession(ApiModel):
    start_time: datetime
    end_time: datetime
    single_price_auction_start_time: datetime | None = None
    single_price_auction_end_time: datetime | None = None


class KrSessions(ApiModel):
    pre_market: MarketSession | None = None
    regular_market: MarketSession | None = None
    after_market: MarketSession | None = None


class KrCalendarDay(ApiModel):
    date: date
    integrated: KrSessions | None = None  # None 이면 휴장일

    @property
    def is_open(self) -> bool:
        return self.integrated is not None and self.integrated.regular_market is not None


class KrMarketCalendar(ApiModel):
    today: KrCalendarDay
    previous_business_day: KrCalendarDay
    next_business_day: KrCalendarDay


# ---- 주문 조회 -------------------------------------------------------------


class OrderExecution(ApiModel):
    filled_quantity: Decimal
    average_filled_price: Decimal | None = None
    filled_amount: Decimal | None = None
    commission: Decimal | None = None
    tax: Decimal | None = None
    filled_at: datetime | None = None
    settlement_date: date | None = None


class Order(ApiModel):
    order_id: str
    symbol: str
    side: str  # BUY, SELL
    order_type: str  # LIMIT, MARKET
    time_in_force: str | None = None
    status: str  # PENDING, PARTIAL_FILLED, FILLED, CANCELED, REJECTED, ...
    price: Decimal | None = None
    quantity: Decimal | None = None
    order_amount: Decimal | None = None
    currency: str
    ordered_at: datetime
    canceled_at: datetime | None = None
    execution: OrderExecution


class OrderAck(ApiModel):
    """주문 생성 응답."""

    order_id: str
    client_order_id: str | None = None


class OrderPage(ApiModel):
    orders: list[Order]
    next_cursor: str | None = None
    has_next: bool = False


# ---- 모델 학습용 시장 데이터 (M7) ----------------------------------------------


class IndexCandle(ApiModel):
    timestamp: datetime  # 문서상 '봉 시작 시각' (종목 캔들은 종료 시각) → 저장 시 1분봉은 +1분
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    volume: Decimal


class IndexCandlePage(ApiModel):
    candles: list[IndexCandle]
    next_before: datetime | None = None


class DailySeriesPage(ApiModel):
    """종목 투자자별 매매동향·프로그램매매·시장 투자자별 매매대금 공통 (records 는 원본 dict 로 보관)."""

    records: list[dict]
    next_until: date | None = None


class RankingPrice(ApiModel):
    last_price: Decimal
    base_price: Decimal
    change_rate: Decimal | None = None


class RankingItem(ApiModel):
    rank: int
    symbol: str
    currency: str
    price: RankingPrice
    trading_volume: Decimal
    trading_amount: Decimal


class RankingPage(ApiModel):
    ranked_at: datetime | None = None
    rankings: list[RankingItem]
