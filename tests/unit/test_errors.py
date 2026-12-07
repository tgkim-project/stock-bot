import httpx
import pytest

from stockbot.toss.errors import (
    InvalidClientError,
    IpNotAllowedError,
    MaintenanceError,
    RateLimitError,
    TokenExpiredError,
    TokenRevokedError,
    TossBadRequestError,
    TossBusinessError,
    TossConflictError,
    TossServerError,
    error_from_response,
)


def _resp(status: int, *, json=None, content: bytes | None = None, headers=None) -> httpx.Response:
    req = httpx.Request("GET", "https://openapi.tossinvest.com/api/v1/x")
    if json is not None:
        return httpx.Response(status, json=json, headers=headers, request=req)
    return httpx.Response(status, content=content or b"", headers=headers, request=req)


def _envelope(code: str, message: str = "msg", request_id: str = "REQ1") -> dict:
    return {"error": {"requestId": request_id, "code": code, "message": message, "data": {"field": "side"}}}


def test_envelope_fields_are_parsed():
    err = error_from_response(_resp(422, json=_envelope("insufficient-buying-power", "부족")))
    assert isinstance(err, TossBusinessError)
    assert err.code == "insufficient-buying-power"
    assert err.message == "부족"
    assert err.request_id == "REQ1"
    assert err.data == {"field": "side"}
    assert "REQ1" in str(err)


@pytest.mark.parametrize(
    ("status", "code", "cls"),
    [
        (401, "token-revoked", TokenRevokedError),
        (401, "expired-token", TokenExpiredError),
        (401, "invalid-token", TokenExpiredError),
        (403, "ip-not-allowed", IpNotAllowedError),
        (409, "opposite-pending-order-exists", TossConflictError),
        (400, "invalid-request", TossBadRequestError),
        (500, "maintenance", MaintenanceError),
        (500, "internal-error", TossServerError),
    ],
)
def test_status_and_code_mapping(status, code, cls):
    err = error_from_response(_resp(status, json=_envelope(code)))
    assert type(err) is cls
    assert err.status == status


def test_oauth_errors():
    err = error_from_response(_resp(401, json={"error": "invalid_client", "error_description": "bad secret"}))
    assert isinstance(err, InvalidClientError)
    assert err.message == "bad secret"

    err = error_from_response(_resp(403, json={"error": "access_denied"}))
    assert isinstance(err, IpNotAllowedError)


def test_rate_limit_retry_after_header():
    err = error_from_response(_resp(429, json=_envelope("rate-limit-exceeded"), headers={"Retry-After": "2"}))
    assert isinstance(err, RateLimitError)
    assert err.retry_after == 2.0


def test_non_json_body_and_header_request_id():
    err = error_from_response(_resp(503, content=b"<html>", headers={"X-Request-Id": "HDR"}))
    assert isinstance(err, TossServerError)
    assert err.request_id == "HDR"
    assert err.code is None
