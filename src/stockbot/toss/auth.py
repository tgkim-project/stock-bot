"""OAuth2 액세스 토큰 관리.

토스 API 특성:
- Client Credentials Grant, 토큰 수명 expires_in(현재 86400초).
- **클라이언트당 유효 토큰은 1개**. 새로 발급하면 직전 토큰은 즉시 무효(401 token-revoked).

그래서:
- 토큰은 이 클래스 하나만 발급한다 (프로세스당 인스턴스 1개).
- 파일에 캐시해서 재시작해도 남은 수명이 충분하면 재사용한다 (불필요한 재발급 = 자기 토큰 무효화).
- 동시에 여러 요청이 만료를 감지해도 재발급은 한 번만 일어나게 한다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from pydantic import SecretStr, ValidationError

from stockbot.toss.backoff import backoff_delay
from stockbot.toss.errors import (
    RateLimitError,
    TossError,
    TossNetworkError,
    TossServerError,
    error_from_response,
)
from stockbot.toss.models import TokenResponse
from stockbot.toss.ratelimit import RateLimiter

log = logging.getLogger(__name__)

TOKEN_PATH = "/oauth2/token"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class AccessToken:
    value: str
    expires_at: datetime

    def seconds_left(self, now: datetime) -> float:
        return (self.expires_at - now).total_seconds()


class TokenManager:
    def __init__(
        self,
        *,
        http: httpx.AsyncClient,
        client_id: str,
        client_secret: SecretStr,
        limiter: RateLimiter,
        cache_path: Path | None = None,
        refresh_margin_seconds: int = 1800,
        max_retries: int = 2,
        clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = http
        self._client_id = client_id
        self._client_secret = client_secret
        self._limiter = limiter
        self._cache_path = cache_path
        self._margin = refresh_margin_seconds
        self._max_retries = max_retries
        self._clock = clock
        self._sleep = sleep
        self._token: AccessToken | None = None
        self._lock = asyncio.Lock()
        self._cache_loaded = False

    @property
    def current(self) -> AccessToken | None:
        return self._token

    async def get_token(self) -> str:
        """유효한 토큰을 돌려준다. 없거나 만료가 임박하면 발급한다."""
        async with self._lock:
            if not self._cache_loaded:
                self._cache_loaded = True
                self._token = self._load_cache()
            if self._token is None or self._token.seconds_left(self._clock()) <= self._margin:
                self._token = await self._issue()
            return self._token.value

    async def refresh(self, stale: str | None = None) -> str:
        """토큰을 재발급한다.

        stale 을 주면, 이미 다른 요청이 재발급해서 현재 토큰이 stale 과 다를 경우 재발급하지 않는다.
        (동시 요청이 각자 재발급하면 서로의 토큰을 무효화하기 때문)
        """
        async with self._lock:
            if stale is not None and self._token is not None and self._token.value != stale:
                return self._token.value
            self._token = await self._issue()
            return self._token.value

    async def _issue(self) -> AccessToken:
        attempt = 0
        while True:
            await self._limiter.acquire("AUTH")
            try:
                resp = await self._http.post(
                    TOKEN_PATH,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self._client_id,
                        "client_secret": self._client_secret.get_secret_value(),
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            except httpx.TransportError as e:
                err: TossError = TossNetworkError(f"토큰 발급 중 네트워크 오류: {type(e).__name__}")
                if attempt < self._max_retries:
                    attempt += 1
                    await self._sleep(backoff_delay(attempt))
                    continue
                raise err from e

            self._limiter.update_from_headers("AUTH", resp.headers)
            if resp.is_success:
                try:
                    parsed = TokenResponse.model_validate(resp.json())
                except (ValueError, ValidationError) as e:
                    raise TossError("토큰 응답을 해석할 수 없습니다", status=resp.status_code) from e
                token = AccessToken(
                    value=parsed.access_token,
                    expires_at=self._clock() + timedelta(seconds=parsed.expires_in),
                )
                log.info("액세스 토큰 발급 완료 (만료: %s)", token.expires_at.isoformat(timespec="seconds"))
                self._save_cache(token)
                return token

            err = error_from_response(resp)
            retryable = isinstance(err, (RateLimitError, TossServerError))
            if retryable and attempt < self._max_retries:
                attempt += 1
                delay = getattr(err, "retry_after", None) or backoff_delay(attempt)
                log.warning("토큰 발급 실패, %.1f초 후 재시도: %s", delay, err)
                await self._sleep(delay)
                continue
            raise err

    # ---- 캐시 -------------------------------------------------------------

    def _load_cache(self) -> AccessToken | None:
        path = self._cache_path
        if path is None or not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("client_id") != self._client_id:
                log.info("토큰 캐시의 client_id 가 달라 무시합니다")
                return None
            token = AccessToken(
                value=str(raw["access_token"]),
                expires_at=datetime.fromisoformat(raw["expires_at"]),
            )
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.warning("토큰 캐시를 읽을 수 없어 무시합니다: %s", type(e).__name__)
            return None
        if token.expires_at.tzinfo is None:
            return None
        return token

    def _save_cache(self, token: AccessToken) -> None:
        path = self._cache_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "client_id": self._client_id,
                        "access_token": token.value,
                        "expires_at": token.expires_at.isoformat(),
                    }
                ),
                encoding="utf-8",
            )
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass  # Windows 등에서는 효과가 제한적
            os.replace(tmp, path)
        except OSError as e:
            log.warning("토큰 캐시 저장 실패 (계속 진행): %s", e)
