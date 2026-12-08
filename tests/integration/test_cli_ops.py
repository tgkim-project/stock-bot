"""stockbot telegram / stockbot report. 텔레그램은 respx 로 가로챈다."""

from datetime import date, datetime
from decimal import Decimal

import respx
from pydantic import SecretStr

from stockbot.cli_ops import run_report, run_telegram
from stockbot.clock import KST
from stockbot.config import Secrets
from stockbot.storage import connect
from stockbot.storage.orders import DailyResult, OrderStore

TOKEN = "123456:TEST-TOKEN-abc"
BOT = f"https://api.telegram.org/bot{TOKEN}"


def secrets(chat_id=None, token=TOKEN):
    return Secrets(_env_file=None, telegram_bot_token=SecretStr(token), telegram_chat_id=chat_id)  # type: ignore[call-arg]


async def test_telegram_without_token():
    lines: list[str] = []
    assert await run_telegram(secrets(token=""), out=lines.append) == 2
    assert "BotFather" in lines[0]


async def test_telegram_finds_chat_ids_then_sends_test_message():
    async with respx.mock() as mock:
        mock.post(f"{BOT}/getMe").respond(json={"ok": True, "result": {"username": "my_stock_bot"}})
        mock.post(f"{BOT}/getUpdates").respond(json={"ok": True, "result": [
            {"update_id": 1, "message": {"chat": {"id": 777, "type": "private", "first_name": "Kim"}, "text": "hi"}},
        ]})
        send = mock.post(f"{BOT}/sendMessage").respond(json={"ok": True, "result": {}})

        lines: list[str] = []
        assert await run_telegram(secrets(), out=lines.append) == 0
        text = "\n".join(lines)
        assert "@my_stock_bot" in text and "TELEGRAM_CHAT_ID=777" in text and not send.called

        lines.clear()
        assert await run_telegram(secrets(chat_id=777), out=lines.append) == 0
        assert send.call_count == 1 and "테스트 메시지를 보냈습니다" in lines[-1]
    assert all(TOKEN not in line for line in lines)


async def test_telegram_bad_token_message():
    async with respx.mock() as mock:
        mock.post(f"{BOT}/getMe").respond(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})
        lines: list[str] = []
        assert await run_telegram(secrets(chat_id=1), out=lines.append) == 1
    assert "토큰이 잘못됐습니다" in lines[-1] and all(TOKEN not in line for line in lines)


def test_report_history(app_config, tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text('name: pt\nstrategy: sma_cross\ntimeframe: 1m\nsymbols: ["AAPL"]\n', "utf-8")
    lines: list[str] = []
    assert run_report(app_config, str(p), out=lines.append) == 0
    assert "일일 결과가 없습니다" in lines[0]

    conn = connect(app_config.db_path)
    OrderStore(conn).save_daily(
        DailyResult("paper", "pt", date(2026, 12, 7), "USD", Decimal(10_000), Decimal("10123.4"), Decimal(9_000),
                    Decimal("23.4"), Decimal("1.2"), 2, 2),
        datetime(2026, 12, 8, 6, 5, tzinfo=KST),
    )
    conn.close()
    lines.clear()
    assert run_report(app_config, "pt", out=lines.append) == 0  # name 으로도
    text = "\n".join(lines)
    assert "2026-12-07" in text and "+1.23%" in text and "기간 실현손익 23.40 USD" in text
