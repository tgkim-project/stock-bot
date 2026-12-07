"""stockbot CLI.

    stockbot check                       토스 API 연결 점검 (조회 전용)
    stockbot sync-data 005930 --interval 1d   과거 캔들 수집 → data/stockbot.db
    stockbot bars 005930 --timeframe 5m  저장된 봉 보기
    stockbot backtest config/strategies/sma_cross.yaml   DB 데이터로 전략 백테스트
    stockbot paper config/strategies/sma_cross.yaml      실시간 시세로 페이퍼 트레이딩 (주문 API 호출 없음)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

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
                run_paper(config, secrets, args.strategy, cash=args.cash, minutes=args.minutes, reset=args.reset)
            )
        except KeyboardInterrupt:
            return 130

    print(f"알 수 없는 명령: {args.command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
