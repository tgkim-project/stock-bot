"""SQLite 연결과 스키마 마이그레이션.

스키마 버전은 PRAGMA user_version 으로 관리한다. 마이그레이션은 추가만 하고 기존 항목은 고치지 않는다.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS: list[str] = [
    # v1: 봉 데이터 + 수집 상태
    """
    CREATE TABLE bars (
        symbol   TEXT    NOT NULL,
        interval TEXT    NOT NULL,          -- '1m' | '1d' (토스 원본 주기만 저장, 나머지는 리샘플링)
        ts       INTEGER NOT NULL,          -- epoch 초. 1m=봉 종료 시각, 1d=거래일 현지 자정
        open     TEXT    NOT NULL,          -- decimal 문자열 (float 금지)
        high     TEXT    NOT NULL,
        low      TEXT    NOT NULL,
        close    TEXT    NOT NULL,
        volume   TEXT    NOT NULL,
        currency TEXT    NOT NULL,
        PRIMARY KEY (symbol, interval, ts)
    ) WITHOUT ROWID;

    CREATE TABLE sync_state (
        symbol          TEXT    NOT NULL,
        interval        TEXT    NOT NULL,
        complete_since  INTEGER,            -- 이 시각(epoch 초) 이후 구간은 빠짐없이 수집됨
        last_synced_at  INTEGER,
        PRIMARY KEY (symbol, interval)
    ) WITHOUT ROWID;
    """,
]


def migrate(conn: sqlite3.Connection) -> int:
    """미적용 마이그레이션을 적용하고 최종 버전을 돌려준다."""
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current > len(MIGRATIONS):
        raise RuntimeError(f"DB 스키마 버전({current})이 코드({len(MIGRATIONS)})보다 새것입니다")
    for version, sql in enumerate(MIGRATIONS[current:], start=current + 1):
        conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
    return conn.execute("PRAGMA user_version").fetchone()[0]


def connect(path: Path | str) -> sqlite3.Connection:
    """DB 를 열고 최신 스키마로 맞춘다. ':memory:' 도 가능."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    migrate(conn)
    return conn
