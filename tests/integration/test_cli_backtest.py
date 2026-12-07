"""stockbot backtest — 임시 DB 에 봉을 넣고 CLI 끝까지 돌린다."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from stockbot.cli_backtest import DISCLAIMER, run_backtest
from stockbot.clock import KST
from stockbot.data.bars import Bar
from stockbot.storage import BarStore, connect

DAY0 = datetime(2025, 1, 1, tzinfo=KST)


def _seed_daily(app_config, symbol: str, closes: list[int]) -> None:
    app_config.data_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(app_config.db_path)
    try:
        BarStore(conn).upsert(
            "1d",
            [
                Bar(symbol, DAY0 + timedelta(days=i), Decimal(c), Decimal(c), Decimal(c), Decimal(c), Decimal(1), "KRW")
                for i, c in enumerate(closes)
            ],
        )
    finally:
        conn.close()


def _strategy(tmp_path: Path, symbols='["005930"]', timeframe="1d") -> Path:
    p = tmp_path / "s.yaml"
    p.write_text(
        f"name: t\nstrategy: sma_cross\ntimeframe: {timeframe}\nsymbols: {symbols}\n"
        "params: {fast: 2, slow: 4, weight: 0.5}\n",
        "utf-8",
    )
    return p


def _run(app_config, path, **kw):
    lines: list[str] = []
    code = run_backtest(app_config, path, out=lines.append, **kw)
    return code, "\n".join(lines)


CLOSES = [100] * 5 + [200] * 5 + [50] * 5 + [100] * 10


def test_backtest_report(app_config, tmp_path):
    _seed_daily(app_config, "005930", CLOSES)
    code, out = _run(app_config, _strategy(tmp_path), trades=5)
    assert code == 0, out
    assert "백테스트: t (1d) 종목 005930 / KRW" in out
    assert "초기 자산" in out and "10,000,000 원" in out
    assert "[단순 보유(buy & hold) 비교 - 비용 제외]" in out
    assert "BUY  005930" in out and "SELL 005930" in out
    assert out.strip().endswith(DISCLAIMER)


def test_backtest_since_until_and_cash(app_config, tmp_path):
    _seed_daily(app_config, "005930", CLOSES)
    code, out = _run(
        app_config, _strategy(tmp_path), since=date(2025, 1, 3), until=date(2025, 1, 10), cash=Decimal(5000)
    )
    assert code == 0, out
    assert "기간: 2025-01-03 ~ 2025-01-10 (8개 시점)" in out
    assert "5,000 원" in out


def test_backtest_missing_data_and_db(app_config, tmp_path):
    code, out = _run(app_config, _strategy(tmp_path))
    assert code == 1 and "DB 가 없습니다" in out

    _seed_daily(app_config, "005930", CLOSES)
    code, out = _run(app_config, _strategy(tmp_path, symbols='["005930", "000660"]'))
    assert code == 1
    assert "stockbot sync-data 000660 --interval 1d" in out

    code, out = _run(app_config, _strategy(tmp_path, timeframe="5m"))
    assert code == 1 and "--interval 1m" in out


def test_backtest_bad_strategy_file(app_config, tmp_path):
    code, out = _run(app_config, tmp_path / "missing.yaml")
    assert code == 2 and "전략 파일이 없습니다" in out
    code, out = _run(app_config, _strategy(tmp_path), since=date(2025, 2, 1), until=date(2025, 1, 1))
    assert code == 2
