from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx
import respx

from stockbot.cli_data import run_bars, run_sync
from stockbot.clock import KST
from stockbot.data.bars import Bar
from stockbot.storage import BarStore, connect

from tests.conftest import BASE_URL, FakeTime, load_fixture

EMPTY = {"result": {"candles": [], "nextBefore": None}}


def _clock():
    return datetime(2026, 3, 27, 12, 0, tzinfo=KST)


async def _sync(app_config, secrets, symbols, **kw):
    lines: list[str] = []
    code = await run_sync(
        app_config, secrets, symbols, "1d", kw.pop("since", date(2026, 3, 1)),
        out=lines.append, clock=_clock, sleep=FakeTime().sleep,
    )
    return code, "\n".join(lines)


async def test_sync_stores_candles(app_config, secrets):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.post("/oauth2/token").respond(json=load_fixture("token"))
        route = mock.get("/api/v1/candles")
        route.side_effect = [httpx.Response(200, json=load_fixture("candles")), httpx.Response(200, json=EMPTY)]
        code, out = await _sync(app_config, secrets, ["005930"])
        assert route.calls[0].request.url.params["adjusted"] == "true"
        assert route.calls[0].request.url.params["count"] == "200"
    assert code == 0, out
    assert "[OK  ] 005930 - 요청 2회, 저장 2건, 보유 2건 (2026-03-24 ~ 2026-03-25)" in out

    conn = connect(app_config.db_path)
    assert BarStore(conn).count("005930", "1d") == 2
    conn.close()


async def test_sync_stops_on_ip_error(app_config, secrets):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.post("/oauth2/token").respond(json=load_fixture("token"))
        mock.get("/api/v1/candles").respond(403, json={"error": {"code": "ip-not-allowed", "message": "x"}})
        code, out = await _sync(app_config, secrets, ["005930", "000660"])
    assert code == 1
    assert "허용 IP" in out
    assert "000660" not in out  # 같은 이유로 실패할 종목은 시도하지 않는다


async def test_sync_continues_after_symbol_error(app_config, secrets):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.post("/oauth2/token").respond(json=load_fixture("token"))
        mock.get("/api/v1/candles", params={"symbol": "XXXX"}).respond(
            404, json={"error": {"code": "stock-not-found", "message": "없음"}}
        )
        mock.get("/api/v1/candles", params={"symbol": "005930"}).respond(json=EMPTY)
        code, out = await _sync(app_config, secrets, ["XXXX", "005930"])
    assert code == 1
    assert "[FAIL] XXXX" in out and "[OK  ] 005930" in out


async def test_sync_requires_credentials(app_config, secrets):
    secrets.toss_client_id = ""
    code, out = await _sync(app_config, secrets, ["005930"])
    assert code == 1 and "TOSS_CLIENT_ID" in out


def _prepare_minutes(app_config):
    t = datetime(2026, 12, 7, 9, 0, tzinfo=KST)
    bars = [
        Bar("005930", t + timedelta(minutes=i), Decimal(100 + i), Decimal(101 + i), Decimal(99 + i),
            Decimal(100 + i), Decimal(1000), "KRW")
        for i in range(1, 21)  # 09:01 ~ 09:20
    ]
    conn = connect(app_config.db_path)
    BarStore(conn).upsert("1m", bars)
    conn.close()


def test_bars_resampled(app_config):
    _prepare_minutes(app_config)
    lines: list[str] = []
    assert run_bars(app_config, "005930", "5m", 2, out=lines.append) == 0
    out = "\n".join(lines)
    assert "005930 5m (KRW)" in out
    assert "2026-12-07 09:15" in out and "2026-12-07 09:20" in out
    assert "09:10" not in out
    assert "5,000" in out  # 5분 거래량 합계


def test_bars_errors(app_config):
    lines: list[str] = []
    assert run_bars(app_config, "005930", "1d", 5, out=lines.append) == 1  # DB 없음
    _prepare_minutes(app_config)
    assert run_bars(app_config, "005930", "7m", 5, out=lines.append) == 2
    assert run_bars(app_config, "005930", "1d", 5, out=lines.append) == 1  # 일봉 없음
    assert "sync-data 005930 --interval 1d" in lines[-1]
