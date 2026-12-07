import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from pydantic import SecretStr

from stockbot.toss.auth import TokenManager
from stockbot.toss.errors import InvalidClientError, TossServerError

from tests.conftest import BASE_URL, FakeTime, load_fixture

TOKEN = load_fixture("token")["access_token"]


def _manager(http, limiter, fake: FakeTime, cache, client_id="test-client") -> TokenManager:
    return TokenManager(
        http=http,
        client_id=client_id,
        client_secret=SecretStr("test-secret"),
        limiter=limiter,
        cache_path=cache,
        refresh_margin_seconds=1800,
        sleep=fake.sleep,
    )


@pytest.fixture
async def http():
    async with httpx.AsyncClient(base_url=BASE_URL) as client:
        yield client


async def test_issue_and_cache(api, http, limiter, fake_time, tmp_path):
    cache = tmp_path / "token.json"
    tm = _manager(http, limiter, fake_time, cache)
    assert await tm.get_token() == TOKEN

    req = api["token"].calls.last.request
    body = req.content.decode()
    assert "grant_type=client_credentials" in body and "client_id=test-client" in body

    saved = json.loads(cache.read_text(encoding="utf-8"))
    assert saved["client_id"] == "test-client"
    assert saved["access_token"] == TOKEN
    assert "test-secret" not in cache.read_text(encoding="utf-8")  # 시크릿은 저장하지 않는다

    # 같은 캐시로 새 매니저를 만들면 재발급하지 않는다 (재시작 시 자기 토큰 무효화 방지)
    tm2 = _manager(http, limiter, fake_time, cache)
    assert await tm2.get_token() == TOKEN
    assert api["token"].call_count == 1


async def test_cache_of_other_client_is_ignored(api, http, limiter, fake_time, tmp_path):
    cache = tmp_path / "token.json"
    future = (datetime.now(timezone.utc) + timedelta(hours=10)).isoformat()
    cache.write_text(json.dumps({"client_id": "other", "access_token": "OLD", "expires_at": future}))
    tm = _manager(http, limiter, fake_time, cache)
    assert await tm.get_token() == TOKEN
    assert api["token"].call_count == 1


async def test_reissue_when_close_to_expiry(api, http, limiter, fake_time, tmp_path):
    cache = tmp_path / "token.json"
    soon = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()  # 여유(30분)보다 짧음
    cache.write_text(json.dumps({"client_id": "test-client", "access_token": "OLD", "expires_at": soon}))
    tm = _manager(http, limiter, fake_time, cache)
    assert await tm.get_token() == TOKEN
    assert api["token"].call_count == 1


async def test_refresh_skips_when_already_refreshed(api, http, limiter, fake_time):
    tm = _manager(http, limiter, fake_time, None)
    current = await tm.get_token()
    # 다른 요청이 이미 재발급해 현재 토큰이 stale 과 다르면 다시 발급하지 않는다
    assert await tm.refresh(stale="SOME-OLD-TOKEN") == current
    assert api["token"].call_count == 1
    await tm.refresh(stale=current)
    assert api["token"].call_count == 2


async def test_invalid_client_is_not_retried(http, limiter, fake_time):
    with respx.mock(base_url=BASE_URL) as mock:
        route = mock.post("/oauth2/token").respond(
            401, json={"error": "invalid_client", "error_description": "Client authentication failed: client_secret"}
        )
        tm = _manager(http, limiter, fake_time, None)
        with pytest.raises(InvalidClientError):
            await tm.get_token()
        assert route.call_count == 1


async def test_server_error_is_retried(http, limiter, fake_time):
    with respx.mock(base_url=BASE_URL) as mock:
        route = mock.post("/oauth2/token")
        route.side_effect = [httpx.Response(503), httpx.Response(200, json=load_fixture("token"))]
        tm = _manager(http, limiter, fake_time, None)
        assert await tm.get_token() == TOKEN
        assert route.call_count == 2


async def test_server_error_gives_up(http, limiter, fake_time):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.post("/oauth2/token").respond(503)
        tm = _manager(http, limiter, fake_time, None)
        with pytest.raises(TossServerError):
            await tm.get_token()
