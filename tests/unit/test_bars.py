from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from stockbot.clock import KST
from stockbot.data.bars import Bar, parse_timeframe, resample

D = Decimal


def m(hh: int, mm: int, o, h, l, c, v=100, symbol="005930") -> Bar:
    """1분봉. ts 는 종료 시각."""
    return Bar(symbol, datetime(2026, 12, 7, hh, mm, tzinfo=KST), D(o), D(h), D(l), D(c), D(v), "KRW")


def test_parse_timeframe():
    assert parse_timeframe("1d").is_daily
    assert parse_timeframe("5m").minutes == 5
    assert parse_timeframe(" 60M ").minutes == 60
    assert parse_timeframe("15m").base_interval == "1m"
    assert str(parse_timeframe("1d")) == "1d"
    for bad in ("7m", "0m", "1h", "1w", "m5"):
        with pytest.raises(ValueError):
            parse_timeframe(bad)


def test_resample_uses_bar_end_time_buckets():
    bars = [m(9, i, 100 + i, 101 + i, 99 + i, 100 + i) for i in range(1, 11)]  # 09:01 ~ 09:10
    out = resample(bars, 5)
    assert [b.ts.strftime("%H:%M") for b in out] == ["09:05", "09:10"]
    first = out[0]  # 09:01~09:05
    assert (first.open, first.high, first.low, first.close) == (D(101), D(106), D(100), D(105))
    assert first.volume == D(500)


def test_zero_volume_filler_bars_are_ignored():
    bars = [
        m(9, 1, 90, 90, 90, 90, v=0),  # 장 시작 전 채움봉 (직전 종가)
        m(9, 2, 100, 105, 99, 104),
        m(9, 3, 104, 104, 104, 104, v=0),
    ]
    out = resample(bars, 5)
    assert len(out) == 1
    assert out[0].open == D(100)  # 채움봉 90 이 시가가 되면 안 된다
    assert out[0].low == D(99)
    assert out[0].volume == D(100)


def test_all_filler_bucket_is_flat():
    out = resample([m(9, 6, 50, 50, 50, 50, v=0), m(9, 7, 51, 51, 51, 51, v=0)], 5)
    assert (out[0].open, out[0].close, out[0].volume) == (D(51), D(51), D(0))


def test_unsorted_input_and_identity():
    bars = [m(9, 2, 1, 1, 1, 2), m(9, 1, 1, 1, 1, 1)]
    out = resample(bars, 1)
    assert [b.ts.minute for b in out] == [1, 2]


def test_hourly_buckets_align_to_kst_clock():
    bars = [m(9, 30, 1, 1, 1, 1), m(10, 0, 1, 1, 1, 1), m(10, 1, 1, 1, 1, 1)]
    out = resample(bars, 60)
    assert [b.ts.strftime("%H:%M") for b in out] == ["10:00", "11:00"]


def test_mixed_symbols_rejected():
    with pytest.raises(ValueError):
        resample([m(9, 1, 1, 1, 1, 1), m(9, 2, 1, 1, 1, 1, symbol="000660")], 5)


def test_unsupported_minutes():
    with pytest.raises(ValueError):
        resample([m(9, 1, 1, 1, 1, 1)], 7)


def test_timestamps_keep_timezone():
    out = resample([m(9, 1, 1, 1, 1, 1)], 5)
    assert out[0].ts.utcoffset() == timedelta(hours=9)
