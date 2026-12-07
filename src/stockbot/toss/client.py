"""토스 API 구성 요소를 조립하는 진입점.

    async with TossClient(config.toss, secrets, token_cache=config.token_cache_path) as toss:
        accounts = await toss.rest.accounts()

TokenManager 는 프로세스당 하나만 있어야 한다 (토큰은 클라이언트당 1개만 유효).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import TracebackType

import httpx

from stockbot import __version__
from stockbot.config import Secrets, TossConfig
from stockbot.toss.auth import TokenManager
from stockbot.toss.http import TossHttpClient
from stockbot.toss.ratelimit import RateLimiter
from stockbot.toss.rest import TossRestClient


class TossClient:
    def __init__(
        self,
        config: TossConfig,
        secrets: Secrets,
        *,
        token_cache: Path | None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        limiter: RateLimiter | None = None,
    ) -> None:
        secrets.require_credentials()
        self._config = config
        self._secrets = secrets
        self._token_cache = token_cache
        self._transport = transport
        self._sleep = sleep
        self._http: httpx.AsyncClient | None = None
        self.limiter = limiter or RateLimiter(config.rate_limit_safety_factor, sleep=sleep)
        self.tokens: TokenManager | None = None
        self._rest: TossRestClient | None = None

    @property
    def rest(self) -> TossRestClient:
        if self._rest is None:
            raise RuntimeError("TossClient 는 async with 안에서 사용하세요")
        return self._rest

    async def __aenter__(self) -> TossClient:
        self._http = httpx.AsyncClient(
            base_url=self._config.base_url,
            timeout=self._config.timeout_seconds,
            transport=self._transport,
            headers={"User-Agent": f"stockbot/{__version__}", "Accept": "application/json"},
        )
        self.tokens = TokenManager(
            http=self._http,
            client_id=self._secrets.toss_client_id,
            client_secret=self._secrets.toss_client_secret,
            limiter=self.limiter,
            cache_path=self._token_cache,
            refresh_margin_seconds=self._config.token_refresh_margin_seconds,
            sleep=self._sleep,
        )
        http = TossHttpClient(
            http=self._http,
            tokens=self.tokens,
            limiter=self.limiter,
            account_seq=self._secrets.toss_account_seq,
            max_retries=self._config.max_retries,
            sleep=self._sleep,
        )
        self._rest = TossRestClient(http)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._http is not None:
            await self._http.aclose()
        self._http = None
        self._rest = None
