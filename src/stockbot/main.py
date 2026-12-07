"""stockbot CLI.

    stockbot check            토스 API 연결 점검 (조회 전용)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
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

    print(f"알 수 없는 명령: {args.command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
