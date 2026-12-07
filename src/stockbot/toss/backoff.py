"""재시도 대기 시간 계산 (지수 백오프 + jitter)."""

from __future__ import annotations

import random
from collections.abc import Callable


def backoff_delay(
    attempt: int,
    *,
    base: float = 1.0,
    cap: float = 30.0,
    rng: Callable[[], float] = random.random,
) -> float:
    """attempt 는 1부터. 1→~1s, 2→~2s, 3→~4s ... (최대 cap). jitter 로 0.5~1.0배."""
    if attempt < 1:
        attempt = 1
    raw = min(cap, base * (2 ** (attempt - 1)))
    return raw * (0.5 + 0.5 * rng())
