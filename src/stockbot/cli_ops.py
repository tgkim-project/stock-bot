"""운영 명령.

    stockbot telegram                         봇 확인 → chat_id 가 없으면 찾아 주고, 있으면 테스트 메시지
    stockbot report config/strategies/x.yaml  일일 결과 기록 (장 마감 때 paper 가 저장)
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from stockbot.check import Printer, _money
from stockbot.config import AppConfig, Secrets
from stockbot.notify import TelegramApi, TelegramError
from stockbot.report import format_history
from stockbot.storage import connect
from stockbot.storage.orders import OrderStore
from stockbot.strategy import StrategyError, load_strategy


async def run_telegram(
    secrets: Secrets, *, out: Printer = print, transport: httpx.AsyncBaseTransport | None = None
) -> int:
    token = secrets.telegram_bot_token.get_secret_value()
    if not token:
        out("TELEGRAM_BOT_TOKEN 이 .env 에 없습니다. 텔레그램 @BotFather 에게 /newbot 으로 봇을 만들고 토큰을 넣으세요.")
        return 2
    api = TelegramApi(token, transport=transport)
    try:
        me = await api.call("getMe")
        out(f"봇 확인: @{(me or {}).get('username', '?')}")
        if secrets.telegram_chat_id is None:
            return await _find_chat_ids(api, out)
        await api.send_message(secrets.telegram_chat_id, "stock-bot 테스트 메시지입니다. 알림이 정상입니다.")
        out(f"테스트 메시지를 보냈습니다 (chat_id {secrets.telegram_chat_id}). 텔레그램에서 확인하세요.")
        return 0
    except TelegramError as e:
        out(f"텔레그램 오류: {e}")
        if e.code == 401:
            out("토큰이 잘못됐습니다. @BotFather 에서 받은 토큰을 다시 확인하세요.")
        elif e.code in (400, 403):
            out("chat_id 가 틀렸거나 봇에게 먼저 메시지를 보내지 않았습니다.")
        elif e.code == 409:
            out("다른 곳(실행 중인 봇)에서 같은 토큰으로 명령을 받고 있습니다. 봇을 멈춘 뒤 다시 실행하세요.")
        return 1
    finally:
        await api.aclose()


async def _find_chat_ids(api: TelegramApi, out: Printer) -> int:
    updates = await api.get_updates(None, 0)  # offset 없이 읽기만 (확인 처리하지 않음)
    chats: dict[int, dict[str, Any]] = {}
    for u in updates:
        chat = (u.get("message") or {}).get("chat") or {}
        if isinstance(chat.get("id"), int):
            chats[chat["id"]] = chat
    if not chats:
        out("봇이 받은 메시지가 없습니다. 텔레그램에서 봇에게 아무 메시지나 보낸 뒤 다시 실행하세요.")
        return 1
    out("봇에게 메시지를 보낸 채팅:")
    for cid, chat in chats.items():
        name = chat.get("username") or chat.get("first_name") or chat.get("title") or ""
        out(f"  TELEGRAM_CHAT_ID={cid}  ({chat.get('type', '?')} {name})")
    out("본인 채팅의 값을 .env 에 넣고 다시 실행하면 테스트 메시지를 보냅니다.")
    return 0


def run_report(
    config: AppConfig, strategy: str, *, days: int = 30, broker: str = "paper", out: Printer = print
) -> int:
    """strategy: 전략 YAML 경로 또는 전략 name."""
    name = strategy
    if strategy.endswith((".yaml", ".yml")) or Path(strategy).exists():
        try:
            name = load_strategy(Path(strategy)).name
        except StrategyError as e:
            out(str(e))
            return 2
    conn = connect(config.db_path)
    try:
        rows = OrderStore(conn).load_daily(broker, name, days)
    finally:
        conn.close()
    if not rows:
        out(f"{name} ({broker}) 의 일일 결과가 없습니다. paper 를 장 마감까지 돌리면 쌓입니다.")
        return 0
    out(f"{name} ({broker}) 최근 {len(rows)}일")
    for line in format_history(rows):
        out(line)
    cur = rows[-1].currency
    total = sum((r.realized_pnl for r in rows), Decimal(0))
    out(f"기간 실현손익 {_money(total, cur)}, 마지막 자산 {_money(rows[-1].end_equity, cur)}")
    return 0
