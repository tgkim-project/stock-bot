from datetime import date
from decimal import Decimal

import pytest

from tests.conftest import load_fixture


async def test_accounts(toss, api):
    api.get("/api/v1/accounts").respond(json=load_fixture("accounts"))
    accounts = await toss.rest.accounts()
    assert accounts[0].account_seq == 1
    assert accounts[0].account_type == "BROKERAGE"
    assert accounts[0].masked_no.endswith("8901")
    assert "1234567" not in accounts[0].masked_no


async def test_holdings(toss, api):
    api.get("/api/v1/holdings").respond(json=load_fixture("holdings"))
    h = await toss.rest.holdings()
    assert h.market_value.amount.krw == Decimal("7200000")
    assert h.items[0].symbol == "005930"
    assert h.items[0].quantity == Decimal("100")
    assert h.items[1].cost.commission == Decimal("3.57")


async def test_buying_power_and_sellable(toss, api):
    bp_route = api.get("/api/v1/buying-power").respond(json=load_fixture("buying_power"))
    api.get("/api/v1/sellable-quantity").respond(json=load_fixture("sellable_quantity"))
    bp = await toss.rest.buying_power("KRW")
    assert bp.cash_buying_power == Decimal("5000000")
    assert bp_route.calls.last.request.url.params["currency"] == "KRW"
    assert await toss.rest.sellable_quantity("005930") == Decimal("100")


async def test_commissions(toss, api):
    api.get("/api/v1/commissions").respond(json=load_fixture("commissions"))
    rates = await toss.rest.commissions()
    kr = next(r for r in rates if r.market_country == "KR")
    assert kr.commission_rate == Decimal("0.00015")


async def test_prices_joins_symbols(toss, api):
    route = api.get("/api/v1/prices").respond(json=load_fixture("prices"))
    prices = await toss.rest.prices(["005930", "000660"])
    assert route.calls.last.request.url.params["symbols"] == "005930,000660"
    assert prices[0].last_price == Decimal("72000")


@pytest.mark.parametrize("bad", [[], ["005930;rm"], ["../x"], ["A" * 3] * 201])
async def test_prices_rejects_bad_symbols(toss, bad):
    with pytest.raises(ValueError):
        await toss.rest.prices(bad)


async def test_stocks_and_warnings(toss, api):
    api.get("/api/v1/stocks").respond(json=load_fixture("stocks"))
    w_route = api.get("/api/v1/stocks/005930/warnings").respond(json=load_fixture("stock_warnings"))
    stocks = await toss.rest.stocks(["005930", "AAPL"])
    assert stocks[0].korean_market_detail is not None
    assert stocks[0].trading_suspended is False
    assert stocks[1].korean_market_detail is None
    warnings = await toss.rest.stock_warnings("005930")
    assert {w.warning_type for w in warnings} == {"OVERHEATED", "VI_STATIC"}
    assert w_route.call_count == 1


async def test_price_limits(toss, api):
    api.get("/api/v1/price-limits").respond(json=load_fixture("price_limits"))
    pl = await toss.rest.price_limits("005930")
    assert pl.lower_limit_price < pl.upper_limit_price


async def test_candles_params_and_parse(toss, api):
    route = api.get("/api/v1/candles").respond(json=load_fixture("candles"))
    page = await toss.rest.candles("005930", "1d", count=2, adjusted=False)
    params = route.calls.last.request.url.params
    assert (params["interval"], params["count"], params["adjusted"]) == ("1d", "2", "false")
    assert "before" not in params
    assert page.candles[0].close_price == Decimal("72000")
    assert page.next_before is not None


@pytest.mark.parametrize(("interval", "count"), [("5m", 10), ("1m", 0), ("1m", 201)])
async def test_candles_validation(toss, interval, count):
    with pytest.raises(ValueError):
        await toss.rest.candles("005930", interval, count=count)


async def test_market_calendar(toss, api):
    route = api.get("/api/v1/market-calendar/KR").respond(json=load_fixture("market_calendar_kr"))
    cal = await toss.rest.market_calendar_kr(date(2026, 3, 25))
    assert route.calls.last.request.url.params["date"] == "2026-03-25"
    assert cal.today.is_open
    assert cal.today.integrated.regular_market.start_time.hour == 9


async def test_market_calendar_holiday(toss, api):
    body = load_fixture("market_calendar_kr")
    body["result"]["today"]["integrated"] = None
    api.get("/api/v1/market-calendar/KR").respond(json=body)
    cal = await toss.rest.market_calendar_kr()
    assert not cal.today.is_open


async def test_orders_and_order(toss, api):
    route = api.get("/api/v1/orders").respond(json=load_fixture("orders"))
    page = await toss.rest.orders("OPEN", limit=50)
    params = route.calls.last.request.url.params
    assert params["status"] == "OPEN" and params["limit"] == "50"
    assert route.calls.last.request.headers["X-Tossinvest-Account"] == "1"
    assert page.orders[1].status == "PARTIAL_FILLED"
    assert page.orders[1].execution.filled_quantity == Decimal("2")

    order_id = load_fixture("order")["result"]["orderId"]
    api.get(f"/api/v1/orders/{order_id}").respond(json=load_fixture("order"))
    order = await toss.rest.order(order_id)
    assert order.status == "FILLED"
    assert order.execution.settlement_date == date(2026, 3, 30)


async def test_orders_limit_validation(toss):
    with pytest.raises(ValueError):
        await toss.rest.orders("CLOSED", limit=101)
