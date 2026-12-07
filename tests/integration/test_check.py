import respx

from stockbot.check import run_check

from tests.conftest import BASE_URL, FakeTime, load_fixture


def _register_all(mock: respx.MockRouter) -> None:
    mock.post("/oauth2/token", name="token").respond(json=load_fixture("token"))
    mock.get("/api/v1/accounts").respond(json=load_fixture("accounts"))
    mock.get("/api/v1/market-calendar/KR").respond(json=load_fixture("market_calendar_kr"))
    mock.get("/api/v1/prices").respond(json=load_fixture("prices"))
    mock.get("/api/v1/holdings", name="holdings").respond(json=load_fixture("holdings"))
    mock.get("/api/v1/buying-power").respond(json=load_fixture("buying_power"))
    mock.get("/api/v1/commissions").respond(json=load_fixture("commissions"))


async def _run(app_config, secrets):
    lines: list[str] = []
    code = await run_check(app_config, secrets, out=lines.append, sleep=FakeTime().sleep, ws_connector=None)
    return code, "\n".join(lines)


async def test_all_ok(app_config, secrets):
    with respx.mock(base_url=BASE_URL) as mock:
        _register_all(mock)
        code, out = await _run(app_config, secrets)
        # 주문 생성/정정/취소 엔드포인트는 한 번도 호출되지 않는다
        assert all(call.request.method == "GET" or call.request.url.path == "/oauth2/token" for call in mock.calls)
    assert code == 0, out
    assert "[OK  ] 계좌 선택 - accountSeq=1" in out
    assert "005930 현재가 72,000 원" in out
    assert "5,000,000 원" in out
    assert "2종목 (국내 1 / 해외 1), 평가금액 7,200,000 원 + 1,785.00 USD" in out
    assert "KR 0.015%" in out
    assert "12345678901" not in out  # 계좌번호 전체는 출력하지 않는다
    assert "[FAIL]" not in out


async def test_us_only_holdings_show_usd_value(app_config, secrets):
    # 미국 주식만 보유하면 원화 평가금액은 0 — USD 금액이 보여야 한다
    body = load_fixture("holdings")
    body["result"]["marketValue"]["amount"] = {"krw": "0", "usd": "1785"}
    body["result"]["items"] = [i for i in body["result"]["items"] if i["marketCountry"] == "US"]
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        _register_all(mock)
        mock["holdings"].respond(json=body)
        code, out = await _run(app_config, secrets)
    assert code == 0, out
    assert "1종목 (국내 0 / 해외 1), 평가금액 1,785.00 USD" in out
    assert "평가금액 0 원" not in out


async def test_ip_not_allowed_stops_early(app_config, secrets):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.post("/oauth2/token").respond(403, json={"error": "access_denied"})
        code, out = await _run(app_config, secrets)
        assert len(mock.calls) == 1
    assert code == 1
    assert "허용 IP" in out


async def test_missing_account_seq_skips_account_calls(app_config, secrets):
    secrets.toss_account_seq = None
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        _register_all(mock)
        code, out = await _run(app_config, secrets)
        assert mock["holdings"].call_count == 0
    assert code == 1
    assert "TOSS_ACCOUNT_SEQ" in out
    assert "accountSeq=1" in out  # 고를 수 있게 목록은 보여준다
    assert "[SKIP] 보유 주식" in out


async def test_missing_credentials(app_config, secrets):
    secrets.toss_client_id = ""
    code, out = await _run(app_config, secrets)
    assert code == 1
    assert "TOSS_CLIENT_ID" in out
