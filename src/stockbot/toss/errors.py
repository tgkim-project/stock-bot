"""토스 API 에러 → 예외 클래스 매핑.

일반 API 에러 envelope:
    {"error": {"requestId": "...", "code": "invalid-request", "message": "...", "data": {...}}}
토큰 발급(OAuth2) 에러:
    {"error": "invalid_client", "error_description": "..."}
"""

from __future__ import annotations

from typing import Any

import httpx


class TossError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        data: Any = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.data = data
        self.request_id = request_id

    def __str__(self) -> str:
        head = " ".join(str(x) for x in (self.status, self.code) if x is not None)
        tail = f" (requestId={self.request_id})" if self.request_id else ""
        return f"[{head}] {self.message}{tail}" if head else f"{self.message}{tail}"


class TossNetworkError(TossError):
    """연결 실패, 타임아웃 등 응답을 받지 못한 경우."""


class TossBadRequestError(TossError):
    """400 / 414 / 415 — 요청 자체가 잘못됨. 재시도 무의미."""


class TossAuthError(TossError):
    """401."""


class TokenExpiredError(TossAuthError):
    """expired-token / invalid-token — 재발급 후 1회 재시도 가능."""


class TokenRevokedError(TossAuthError):
    """token-revoked — 다른 곳에서 새 토큰을 발급해 이 토큰이 무효화됨. 자동 재발급하면 서로 무효화하므로 멈춘다."""


class InvalidClientError(TossAuthError):
    """토큰 발급 시 client_id / client_secret 오류."""


class TossForbiddenError(TossError):
    """403."""


class IpNotAllowedError(TossForbiddenError):
    """허용 IP 목록에 없는 IP 에서 호출."""


class TossNotFoundError(TossError):
    """404."""


class TossConflictError(TossError):
    """409 — 이미 처리 중/이미 체결·취소됨/반대 방향 미체결 존재 등."""


class TossBusinessError(TossError):
    """422 — 매수가능금액 부족, 주문 불가 시간, 거래 제한 등 비즈니스 규칙 위반."""


class RateLimitError(TossError):
    """429."""

    def __init__(self, *args: Any, retry_after: float | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.retry_after = retry_after


class TossServerError(TossError):
    """5xx."""


class MaintenanceError(TossServerError):
    """500 maintenance — 시스템 점검 중."""


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def error_from_response(resp: httpx.Response) -> TossError:
    status = resp.status_code
    header_request_id = resp.headers.get("X-Request-Id")
    code: str | None = None
    message = resp.reason_phrase or "요청 실패"
    data: Any = None
    request_id = header_request_id

    try:
        body = resp.json()
    except ValueError:
        body = None

    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):  # 일반 API envelope
            code = err.get("code")
            message = err.get("message") or message
            data = err.get("data")
            request_id = err.get("requestId") or header_request_id
        elif isinstance(err, str):  # OAuth2 형식
            code = err
            message = body.get("error_description") or err

    kwargs: dict[str, Any] = {"status": status, "code": code, "data": data, "request_id": request_id}

    if status == 401:
        if code == "token-revoked":
            return TokenRevokedError(message, **kwargs)
        if code in ("expired-token", "invalid-token"):
            return TokenExpiredError(message, **kwargs)
        if code == "invalid_client":
            return InvalidClientError(message, **kwargs)
        return TossAuthError(message, **kwargs)
    if status == 403:
        if code in ("ip-not-allowed", "access_denied"):
            return IpNotAllowedError(message, **kwargs)
        return TossForbiddenError(message, **kwargs)
    if status == 404:
        return TossNotFoundError(message, **kwargs)
    if status == 409:
        return TossConflictError(message, **kwargs)
    if status == 422:
        return TossBusinessError(message, **kwargs)
    if status == 429:
        return RateLimitError(message, retry_after=_parse_retry_after(resp.headers.get("Retry-After")), **kwargs)
    if status >= 500:
        if code == "maintenance":
            return MaintenanceError(message, **kwargs)
        return TossServerError(message, **kwargs)
    if 400 <= status < 500:
        return TossBadRequestError(message, **kwargs)
    return TossError(message, **kwargs)
