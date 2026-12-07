"""토스 API HTTP 호출 공통 처리.

- 인증 헤더 / 계좌 헤더(X-Tossinvest-Account) 부착
- 그룹별 호출 한도 대기
- 에러 응답 → 예외 변환, requestId 로깅
- 재시도 정책:
    * 429: 서버가 처리하지 않은 요청이므로 모든 메서드 재시도 (Retry-After 준수)
    * 5xx(점검 제외) / 네트워크 오류: GET 만 재시도. POST 는 retry_unsafe=True 일 때만
      (주문 생성은 clientOrderId 멱등키가 있을 때만 재시도해야 하므로 호출 측이 결정)
    * 401 expired-token / invalid-token: 토큰 재발급 후 1회 재시도
    * 401 token-revoked: 재시도하지 않고 예외 (자동 재발급은 다른 프로세스와 서로 무효화 경쟁을 일으킴)
- 헤더와 토큰은 로그에 남기지 않는다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from stockbot.toss.auth import TokenManager
from stockbot.toss.backoff import backoff_delay
from stockbot.toss.errors import (
    MaintenanceError,
    RateLimitError,
    TokenExpiredError,
    TossError,
    TossNetworkError,
    TossServerError,
    error_from_response,
)
from stockbot.toss.ratelimit import RateLimiter

log = logging.getLogger(__name__)

ACCOUNT_HEADER = "X-Tossinvest-Account"


class AccountNotConfiguredError(TossError):
    """계좌 헤더가 필요한 API 인데 accountSeq 가 설정되지 않음."""


def _clean_params(params: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if params is None:
        return None
    return {k: v for k, v in params.items() if v is not None}


class TossHttpClient:
    def __init__(
        self,
        *,
        http: httpx.AsyncClient,
        tokens: TokenManager,
        limiter: RateLimiter,
        account_seq: int | None = None,
        max_retries: int = 3,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = http
        self._tokens = tokens
        self._limiter = limiter
        self.account_seq = account_seq
        self._max_retries = max_retries
        self._sleep = sleep

    async def get(
        self,
        path: str,
        *,
        group: str,
        params: Mapping[str, Any] | None = None,
        account: bool = False,
    ) -> Any:
        return await self.request("GET", path, group=group, params=params, account=account)

    async def request(
        self,
        method: str,
        path: str,
        *,
        group: str,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        account: bool = False,
        retry_unsafe: bool = False,
    ) -> Any:
        """요청을 보내고 응답의 `result` 를 돌려준다."""
        method = method.upper()
        safe_to_retry = method == "GET" or retry_unsafe
        account_header: str | None = None
        if account:
            if self.account_seq is None:
                raise AccountNotConfiguredError(
                    "이 API 는 계좌 헤더가 필요합니다. .env 에 TOSS_ACCOUNT_SEQ 를 설정하세요."
                )
            account_header = str(self.account_seq)

        attempt = 0
        token_refreshed = False
        while True:
            token = await self._tokens.get_token()
            headers = {"Authorization": f"Bearer {token}"}
            if account_header is not None:
                headers[ACCOUNT_HEADER] = account_header

            await self._limiter.acquire(group)
            try:
                resp = await self._http.request(
                    method, path, params=_clean_params(params), json=json, headers=headers
                )
            except httpx.TransportError as e:
                err: TossError = TossNetworkError(f"네트워크 오류: {type(e).__name__} ({method} {path})")
                if safe_to_retry and attempt < self._max_retries:
                    attempt += 1
                    delay = backoff_delay(attempt)
                    log.warning("%s — %.1f초 후 재시도 (%d/%d)", err, delay, attempt, self._max_retries)
                    await self._sleep(delay)
                    continue
                raise err from e

            self._limiter.update_from_headers(group, resp.headers)

            if resp.is_success:
                try:
                    body = resp.json()
                except ValueError as e:
                    raise TossError(
                        f"응답을 JSON 으로 해석할 수 없습니다 ({method} {path})",
                        status=resp.status_code,
                        request_id=resp.headers.get("X-Request-Id"),
                    ) from e
                if isinstance(body, dict) and "result" in body:
                    return body["result"]
                return body

            err = error_from_response(resp)
            log.warning("토스 API 오류: %s %s → %s", method, path, err)

            if isinstance(err, TokenExpiredError) and not token_refreshed:
                token_refreshed = True
                await self._tokens.refresh(stale=token)
                continue

            if isinstance(err, RateLimitError) and attempt < self._max_retries:
                attempt += 1
                delay = err.retry_after if err.retry_after is not None else backoff_delay(attempt)
                self._limiter.penalize(group, delay)  # 다음 acquire 가 그만큼 기다린다
                continue

            if (
                isinstance(err, TossServerError)
                and not isinstance(err, MaintenanceError)
                and safe_to_retry
                and attempt < self._max_retries
            ):
                attempt += 1
                await self._sleep(backoff_delay(attempt))
                continue

            raise err
