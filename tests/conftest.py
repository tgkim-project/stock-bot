"""공용 테스트 도구.

- 실제 토스 서버는 호출하지 않는다. respx 로 httpx 요청을 가로챈다.
- FakeTime: sleep 하면 시계가 그만큼 앞으로 간다 → 호출 한도·백오프 대기를 즉시 끝낸다.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import respx
from pydantic import SecretStr

from stockbot.config import AppConfig, Secrets
from stockbot.toss.client import TossClient
from stockbot.toss.ratelimit import KST, RateLimiter

FIXTURES = Path(__file__).parent / "fixtures"
BASE_URL = "https://openapi.tossinvest.com"


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class FakeTime:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


NON_PEAK = datetime(2026, 12, 7, 11, 0, tzinfo=KST)


@pytest.fixture
def fake_time() -> FakeTime:
    return FakeTime()


@pytest.fixture
def limiter(fake_time: FakeTime) -> RateLimiter:
    return RateLimiter(0.7, clock=fake_time.monotonic, sleep=fake_time.sleep, now_kst=lambda: NON_PEAK)


@pytest.fixture
def secrets() -> Secrets:
    return Secrets(  # type: ignore[call-arg]
        _env_file=None,
        toss_client_id="test-client",
        toss_client_secret=SecretStr("test-secret"),
        toss_account_seq=1,
    )


@pytest.fixture
def app_config(tmp_path: Path) -> AppConfig:
    return AppConfig(data_dir=tmp_path / "data")


@pytest.fixture
def api() -> Iterator[respx.MockRouter]:
    """토큰 발급은 기본으로 성공하도록 등록된 가짜 토스 서버."""
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        mock.post("/oauth2/token", name="token").respond(json=load_fixture("token"))
        yield mock


@pytest.fixture
async def toss(
    app_config: AppConfig,
    secrets: Secrets,
    api: respx.MockRouter,
    fake_time: FakeTime,
    limiter: RateLimiter,
) -> AsyncIterator[TossClient]:
    async with TossClient(
        app_config.toss,
        secrets,
        token_cache=app_config.token_cache_path,
        sleep=fake_time.sleep,
        limiter=limiter,
    ) as client:
        yield client
