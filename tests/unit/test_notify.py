"""텔레그램 알림·명령. 실제 텔레그램 서버는 호출하지 않는다 (respx / 가짜 API)."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from pydantic import SecretStr

from stockbot.config import NotifyConfig, Secrets
from stockbot.notify import NullNotifier, TelegramApi, TelegramError, TelegramNotifier, build_notifier, parse_command

TOKEN = "123456:TEST-TOKEN-abc"
BOT = f"https://api.telegram.org/bot{TOKEN}"
NOW = datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc)


def test_parse_command():
    assert parse_command("/status") == ("status", "")
    assert parse_command("  /stop 점검 중 ") == ("stop", "점검 중")
    assert parse_command("/Status@MyStockBot") == ("status", "")
    assert parse_command("hello") is None
    assert parse_command("/") is None


# ── TelegramApi (respx) ───────────────────────────────────
async def test_api_send_message_payload_and_truncation():
    async with respx.mock(assert_all_called=True) as mock:
        route = mock.post(f"{BOT}/sendMessage").respond(json={"ok": True, "result": {"message_id": 1}})
        api = TelegramApi(TOKEN)
        await api.send_message(42, "x" * 5000)
        await api.aclose()
    body = json.loads(route.calls[0].request.content)
    assert body["chat_id"] == 42 and len(body["text"]) <= 4000 and body["text"].endswith("(생략)")


async def test_api_errors_never_contain_token():
    async with respx.mock() as mock:
        mock.post(f"{BOT}/sendMessage").respond(
            429, json={"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 7}}
        )
        mock.post(f"{BOT}/getMe").mock(side_effect=httpx.ConnectError("boom", request=None))
        mock.post(f"{BOT}/getUpdates").respond(502, text="<html>bad gateway</html>")
        api = TelegramApi(TOKEN)
        with pytest.raises(TelegramError) as e1:
            await api.send_message(1, "hi")
        with pytest.raises(TelegramError) as e2:
            await api.call("getMe")
        with pytest.raises(TelegramError) as e3:
            await api.get_updates(None, 0)
        await api.aclose()
    assert e1.value.code == 429 and e1.value.retry_after == 7
    assert e3.value.code == 502
    for e in (e1, e2, e3):
        assert TOKEN not in str(e.value) and "TEST-TOKEN" not in str(e.value)
        assert e.value.__cause__ is None  # 원인 체인(URL 포함)도 숨김
        assert e.value.__context__ is None or e.value.__suppress_context__


# ── TelegramNotifier (가짜 API) ───────────────────────────
class FakeApi:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.fail: list[TelegramError] = []
        self.updates: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def send_message(self, chat_id, text):
        if self.fail:
            raise self.fail.pop(0)
        self.sent.append((chat_id, text))

    async def get_updates(self, offset, timeout):
        return await self.updates.get()

    async def aclose(self):
        self.closed = True


async def no_sleep(_):
    await asyncio.sleep(0)


def make(api, **kw):
    return TelegramNotifier(api, 42, clock=lambda: NOW, sleep=no_sleep, **kw)


def msg(text, chat=42, age=0, uid=1):
    return {"update_id": uid, "message": {"chat": {"id": chat}, "text": text, "date": int(NOW.timestamp()) - age}}


async def test_sends_in_order_and_flushes_on_close():
    api = FakeApi()
    n = make(api, commands=False)
    n.start()
    for i in range(3):
        n.notify(f"m{i}")
    await n.aclose()
    assert [t for _, t in api.sent] == ["m0", "m1", "m2"] and api.closed


async def test_retries_rate_limit_but_not_bad_token():
    api = FakeApi()
    api.fail = [TelegramError("429", code=429, retry_after=1)]
    n = make(api, commands=False)
    n.start()
    n.notify("a")
    await n.aclose()
    assert [t for _, t in api.sent] == ["a"]

    api2 = FakeApi()
    api2.fail = [TelegramError("401", code=401), TelegramError("x", code=401)]
    n2 = make(api2, commands=False)
    n2.start()
    n2.notify("a")
    await n2.aclose()
    assert api2.sent == [] and n2.failed == 1 and len(api2.fail) == 1  # 한 번만 시도


async def test_queue_drops_oldest_when_full():
    n = make(FakeApi(), commands=False, max_queue=2)
    for t in ("a", "b", "c"):
        n.notify(t)
    assert n.dropped == 1 and n._q.qsize() == 2


async def test_commands_only_from_own_chat_and_not_stale():
    api = FakeApi()
    calls = []

    async def handler(name, args):
        calls.append((name, args))
        return f"ok {name}"

    n = make(api, handler=handler)
    await n.handle_update(msg("/stop 점검"))
    await n.handle_update(msg("/stop", chat=999))  # 남의 채팅
    await n.handle_update(msg("/resume", age=600))  # 10분 전 명령
    await n.handle_update(msg("그냥 메시지"))
    await n.handle_update({"update_id": 5, "edited_message": {}})
    assert calls == [("stop", "점검")]
    queued = [n._q.get_nowait() for _ in range(n._q.qsize())]
    assert queued[0] == "ok stop"
    assert "실행하지 않았습니다" in queued[1] and "/help" in queued[2]


async def test_receiver_loop_dispatches_and_handler_errors_are_reported():
    api = FakeApi()

    async def handler(name, args):
        if name == "boom":
            raise RuntimeError("x")
        return "pong"

    n = make(api, handler=handler)
    n.start()
    await api.updates.put([msg("/ping", uid=10), msg("/boom", uid=11)])
    for _ in range(50):
        await asyncio.sleep(0)
    await n.aclose()
    texts = [t for _, t in api.sent]
    assert texts[0] == "pong" and "처리 오류" in texts[1]


def test_build_notifier_needs_token_and_chat_id():
    def secrets(**kw):
        return Secrets(_env_file=None, **kw)  # type: ignore[call-arg]

    n, why = build_notifier(NotifyConfig(), secrets())
    assert isinstance(n, NullNotifier) and "TELEGRAM_BOT_TOKEN" in why
    n, why = build_notifier(NotifyConfig(), secrets(telegram_bot_token=SecretStr(TOKEN)))
    assert isinstance(n, NullNotifier) and "TELEGRAM_CHAT_ID" in why
    n, why = build_notifier(NotifyConfig(telegram=False), secrets(telegram_bot_token=SecretStr(TOKEN), telegram_chat_id=1))
    assert isinstance(n, NullNotifier) and "꺼짐" in why
    n, why = build_notifier(NotifyConfig(), secrets(telegram_bot_token=SecretStr(TOKEN), telegram_chat_id="42"))
    assert isinstance(n, TelegramNotifier) and n.chat_id == 42 and "켜짐" in why
    assert TOKEN not in why


def test_secrets_strip_and_blank_chat_id():
    s = Secrets(_env_file=None, telegram_bot_token=f"  {TOKEN}\n", telegram_chat_id=" ")  # type: ignore[call-arg]
    assert s.telegram_bot_token.get_secret_value() == TOKEN and s.telegram_chat_id is None
    assert TOKEN not in repr(s)


async def test_stale_command_age_boundary():
    api = FakeApi()
    seen = []

    async def handler(name, args):
        seen.append(name)
        return ""

    n = make(api, handler=handler, max_command_age=timedelta(minutes=5))
    await n.handle_update(msg("/status", age=299))
    await n.handle_update(msg("/status", age=301))
    assert seen == ["status"]
