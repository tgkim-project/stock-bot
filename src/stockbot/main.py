"""stockbot CLI.

    stockbot check                       토스 API 연결 점검 (조회 전용)
    stockbot sync-data 005930 --interval 1d   과거 캔들 수집 → data/stockbot.db
    stockbot sync-market --top 30             모델용 지수·수급·랭킹 수집 → data/market.db
    stockbot bars 005930 --timeframe 5m  저장된 봉 보기
    stockbot backtest config/strategies/sma_cross.yaml   DB 데이터로 전략 백테스트
    stockbot paper config/strategies/sma_cross.yaml      실시간 시세로 페이퍼 트레이딩 (주문 API 호출 없음)
    stockbot report config/strategies/sma_cross.yaml     일일 결과 기록
    stockbot telegram                    텔레그램 봇 확인 / chat_id 찾기 / 테스트 메시지
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from collections.abc import Coroutine
from datetime import date, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from stockbot import __version__
from stockbot.config import ConfigError, load_config, load_secrets

DEFAULT_CONFIG = Path("config/settings.yaml")


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # httpx 의 INFO 로그는 요청마다 찍혀 시끄럽다. 우리 쪽에서 필요한 것만 남긴다.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def _until_sigterm(coro: Coroutine[Any, Any, int]) -> int:
    """SIGTERM(docker stop)을 받으면 Ctrl+C 처럼 정리하고 끝낸다. Windows 에서는 신호 처리기를 못 단다."""
    task = asyncio.ensure_future(coro)
    loop = asyncio.get_running_loop()
    with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
    return await task


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stockbot", description="토스증권 Open API 자동매매 봇")
    parser.add_argument("--version", action="version", version=f"stockbot {__version__}")
    parser.add_argument(
        "--config", type=Path, default=None, help=f"설정 파일 경로 (기본: {DEFAULT_CONFIG}, 없으면 기본값)"
    )
    parser.add_argument("--env-file", type=Path, default=Path(".env"), help="비밀값 파일 (기본: .env)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="토스 API 연결 점검 (조회만, 주문 없음)")
    p_check.add_argument("--symbol", default="005930", help="시세 조회에 쓸 종목 (기본: 005930)")

    p_sync = sub.add_parser("sync-data", help="과거 캔들을 받아 DB 에 저장 (증분)")
    p_sync.add_argument("symbols", nargs="+", help="종목 심볼 (예: 005930 AAPL)")
    p_sync.add_argument("--interval", choices=["1d", "1m"], default="1d", help="원본 주기 (기본: 1d)")
    p_sync.add_argument(
        "--since", type=date.fromisoformat, default=None, help="YYYY-MM-DD 이후 (기본: 설정의 history 기간)"
    )

    p_mkt = sub.add_parser("sync-market", help="모델 학습용 시장 데이터 수집: 지수·수급·랭킹 → data/market.db (조회만)")
    p_mkt.add_argument("--symbols", nargs="*", default=[], help="수급을 받을 국내 종목")
    p_mkt.add_argument("--top", type=int, default=0, help="거래대금 상위 N 종목도 대상에 넣기 (투자 유의 제외, 0~100)")
    p_mkt.add_argument("--since", type=date.fromisoformat, default=None, help="YYYY-MM-DD 이후 (기본: 설정의 history 기간)")
    p_mkt.add_argument("--candles", action="store_true", help="대상 종목 1분봉도 받기 (→ data/market.db)")
    p_mkt.add_argument("--listed-daily", action="store_true", help="KOSPI·KOSDAQ 보통 주식 목록과 전 종목 일봉 받기")
    p_mkt.add_argument("--pit-top", type=int, default=0,
                       help="날짜별(그날 아침 기준) 거래대금 상위 N 에 한 번이라도 든 종목도 대상 (0~1000)")
    p_mkt.add_argument("--deadline", type=time.fromisoformat, default=None,
                       help="HH:MM (KST) 이 지나면 다음 종목을 시작하지 않음")
    p_mkt.add_argument("--concurrency", type=int, default=1,
                       help="종목 일봉·종목별 수집을 N 종목씩 동시에 (1~8, 기본 1). 다른 봇이 장중일 땐 1")

    p_bars = sub.add_parser("bars", help="DB 에 저장된 봉 보기 (분봉은 1분봉을 리샘플링)")
    p_bars.add_argument("symbol")
    p_bars.add_argument("--timeframe", default="1d", help="1d, 1m, 3m, 5m, 10m, 15m, 30m, 60m ... (기본: 1d)")
    p_bars.add_argument("--limit", type=int, default=20, help="최근 몇 개 (기본: 20)")

    p_bt = sub.add_parser("backtest", help="DB 에 저장된 봉으로 전략 백테스트")
    p_bt.add_argument("strategy", type=Path, help="전략 설정 YAML (예: config/strategies/sma_cross.yaml)")
    p_bt.add_argument("--since", type=date.fromisoformat, default=None, help="시작일 YYYY-MM-DD (기본: 데이터 처음)")
    p_bt.add_argument("--until", type=date.fromisoformat, default=None, help="종료일 YYYY-MM-DD (기본: 데이터 끝)")
    p_bt.add_argument("--cash", type=Decimal, default=None, help="초기 현금 (기본: 설정의 backtest.initial_cash)")
    p_bt.add_argument("--trades", type=int, default=10, help="출력할 최근 체결 수 (기본: 10)")

    p_paper = sub.add_parser("paper", help="실시간 시세로 페이퍼 트레이딩 (가상 체결, 실제 주문 없음)")
    p_paper.add_argument("strategy", type=Path, help="전략 설정 YAML")
    p_paper.add_argument("--minutes", type=float, default=None, help="이 시간(분) 후 종료 (기본: Ctrl+C 까지)")
    p_paper.add_argument("--cash", type=Decimal, default=None, help="새 페이퍼 계좌 초기 현금 (기본: backtest.initial_cash)")
    p_paper.add_argument("--reset", action="store_true", help="이 전략의 페이퍼 계좌·주문·체결 기록 초기화")

    p_live = sub.add_parser("live", help="실거래 (실제 돈으로 토스 주문). live.enabled + --i-understand-real-money 필요")
    p_live.add_argument("strategy", type=Path, help="전략 설정 YAML")
    p_live.add_argument("--minutes", type=float, default=None, help="이 시간(분) 후 종료 (기본: Ctrl+C 까지)")
    p_live.add_argument(
        "--i-understand-real-money", dest="confirmed", action="store_true",
        help="실제 돈으로 주문한다는 것을 이해했다는 확인 (없으면 시작하지 않음)",
    )

    p_rep = sub.add_parser("report", help="일일 결과 기록 보기 (paper/live 가 장 마감 때 저장)")
    p_rep.add_argument("strategy", help="전략 설정 YAML 또는 전략 name")
    p_rep.add_argument("--days", type=int, default=30, help="최근 며칠 (기본: 30)")
    p_rep.add_argument("--live", action="store_true", help="실거래 기록 보기 (기본: 페이퍼)")

    sub.add_parser("telegram", help="텔레그램 봇 확인, chat_id 찾기, 테스트 메시지")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # 콘솔 인코딩에 없는 문자로 죽지 않게

    args = build_parser().parse_args(argv)
    try:
        if args.config is not None:
            config = load_config(args.config)
        else:
            config = load_config(DEFAULT_CONFIG if DEFAULT_CONFIG.exists() else None)
        secrets = load_secrets(args.env_file if args.env_file.exists() else None)
    except ConfigError as e:
        print(f"설정 오류: {e}", file=sys.stderr)
        return 2

    setup_logging(config.log_level)

    if args.command == "check":
        from stockbot.check import run_check

        return asyncio.run(run_check(config, secrets, symbol=args.symbol))

    if args.command == "sync-data":
        from stockbot.cli_data import run_sync

        return asyncio.run(run_sync(config, secrets, args.symbols, args.interval, args.since))

    if args.command == "sync-market":
        from stockbot.cli_market import run_sync_market

        return asyncio.run(
            run_sync_market(
                config, secrets, symbols=args.symbols, top=args.top, since=args.since, candles=args.candles,
                listed_daily=args.listed_daily, pit_top=args.pit_top, deadline=args.deadline,
                concurrency=args.concurrency,
            )
        )

    if args.command == "bars":
        from stockbot.cli_data import run_bars

        return run_bars(config, args.symbol, args.timeframe, args.limit)

    if args.command == "backtest":
        from stockbot.cli_backtest import run_backtest

        return run_backtest(
            config, args.strategy, since=args.since, until=args.until, cash=args.cash, trades=args.trades
        )

    if args.command == "paper":
        from stockbot.app import run_paper

        try:
            return asyncio.run(
                _until_sigterm(
                    run_paper(config, secrets, args.strategy, cash=args.cash, minutes=args.minutes, reset=args.reset)
                )
            )
        except KeyboardInterrupt:
            return 130

    if args.command == "live":
        from stockbot.live_runner import run_live

        try:
            return asyncio.run(
                _until_sigterm(
                    run_live(config, secrets, args.strategy, confirmed=args.confirmed, minutes=args.minutes)
                )
            )
        except KeyboardInterrupt:
            return 130

    if args.command == "report":
        from stockbot.cli_ops import run_report

        return run_report(config, args.strategy, days=args.days, broker="toss" if args.live else "paper")

    if args.command == "telegram":
        from stockbot.cli_ops import run_telegram

        return asyncio.run(run_telegram(secrets))

    print(f"알 수 없는 명령: {args.command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
