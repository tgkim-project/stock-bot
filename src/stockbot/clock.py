"""시간대와 현재 시각.

내부 시각은 항상 timezone-aware 로 다룬다. 한국은 서머타임이 없어 KST 는 고정 오프셋으로 충분하다.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

KST = timezone(timedelta(hours=9), "KST")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_kst() -> datetime:
    return datetime.now(KST)


def kst_midnight(d: date) -> datetime:
    return datetime.combine(d, time(0, 0), tzinfo=KST)


def ensure_aware(dt: datetime, default_tz: timezone = KST) -> datetime:
    """naive datetime 은 default_tz(KST) 로 간주한다."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=default_tz)
