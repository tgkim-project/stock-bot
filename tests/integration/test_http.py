import httpx
import pytest

from stockbot.toss.errors import MaintenanceError, TokenRevokedError, TossServerError
from stockbot.toss.http import AccountNotConfiguredError

from tests.conftest import load_fixture

ACCOUNTS = load_fixture("accounts")
TOKEN = load_fixture("token")["access_token"]


def _err(code: str) -> dict:
    return {"error": {"requestId": "R", "code": code, "message": code}}


async def _http(toss):
    return toss.rest._http  # 내부 TossHttpClient


async def test_auth_and_account_headers(toss, api):
    route = api.get("/api/v1/holdings").respond(json=load_fixture("holdings"))
    await toss.rest.holdings()
    req = route.calls.last.request
    assert req.headers["Authorization"] == f"Bearer {TOKEN}"
    assert req.headers["X-Tossinvest-Account"] == "1"


async def test_account_header_not_sent_for_market_data(toss, api):
    route = api.get("/api/v1/prices").respond(json=load_fixture("prices"))
    await toss.rest.prices(["005930"])
    assert "X-Tossinvest-Account" not in route.calls.last.request.headers


async def test_missing_account_seq(toss, api):
    http = await _http(toss)
    http.account_seq = None
    with pytest.raises(AccountNotConfiguredError):
        await toss.rest.holdings()


async def test_get_retries_on_5xx(toss, api, fake_time):
    route = api.get("/api/v1/accounts")
    route.side_effect = [httpx.Response(503), httpx.Response(200, json=ACCOUNTS)]
    accounts = await toss.rest.accounts()
    assert accounts[0].account_seq == 1
    assert route.call_count == 2


async def test_get_gives_up_after_max_retries(toss, api):
    route = api.get("/api/v1/accounts").respond(502)
    with pytest.raises(TossServerError):
        await toss.rest.accounts()
    assert route.call_count == 1 + 3  # 최초 1회 + 재시도 3회


async def test_post_is_not_retried_on_5xx(toss, api):
    route = api.post("/api/v1/some-write").respond(503)
    http = await _http(toss)
    with pytest.raises(TossServerError):
        await http.request("POST", "/api/v1/some-write", group="ORDER", json={})
    assert route.call_count == 1


async def test_post_is_not_retried_on_network_error(toss, api):
    route = api.post("/api/v1/some-write")
    route.side_effect = httpx.ReadTimeout("timeout")
    http = await _http(toss)
    with pytest.raises(Exception):
        await http.request("POST", "/api/v1/some-write", group="ORDER", json={})
    assert route.call_count == 1


async def test_get_retries_on_network_error(toss, api):
    route = api.get("/api/v1/accounts")
    route.side_effect = [httpx.ConnectError("boom"), httpx.Response(200, json=ACCOUNTS)]
    await toss.rest.accounts()
    assert route.call_count == 2


async def test_429_waits_retry_after(toss, api, fake_time):
    route = api.get("/api/v1/accounts")
    route.side_effect = [
        httpx.Response(429, json=_err("rate-limit-exceeded"), headers={"Retry-After": "2"}),
        httpx.Response(200, json=ACCOUNTS),
    ]
    start = fake_time.now
    await toss.rest.accounts()
    assert route.call_count == 2
    assert fake_time.now - start >= 2.0


async def test_expired_token_is_refreshed_once(toss, api):
    route = api.get("/api/v1/accounts")
    route.side_effect = [httpx.Response(401, json=_err("expired-token")), httpx.Response(200, json=ACCOUNTS)]
    await toss.rest.accounts()
    assert route.call_count == 2
    assert api["token"].call_count == 2  # 최초 발급 + 재발급 1회


async def test_token_revoked_is_not_auto_reissued(toss, api):
    route = api.get("/api/v1/accounts").respond(401, json=_err("token-revoked"))
    with pytest.raises(TokenRevokedError):
        await toss.rest.accounts()
    assert route.call_count == 1
    assert api["token"].call_count == 1


async def test_maintenance_is_not_retried(toss, api):
    route = api.get("/api/v1/accounts").respond(500, json=_err("maintenance"))
    with pytest.raises(MaintenanceError):
        await toss.rest.accounts()
    assert route.call_count == 1
