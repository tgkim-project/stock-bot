"""킬스위치: `data/KILL` 파일이 있으면 신규 주문을 전부 막는다.

- 사람이 파일을 만들어도 되고(`New-Item data/KILL`), 봇이 이상을 감지하면 스스로 만든다
  (주문 상태 불명, 잔고 불일치, 연속 오류 등).
- 해제는 사람만: 원인을 확인한 뒤 파일을 지우거나 텔레그램 /resume. 봇은 절대 스스로 지우지 않는다
  (clear() 는 사람의 명시적 명령을 처리할 때만 부른다).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from stockbot.clock import now_kst

log = logging.getLogger(__name__)


class KillSwitch:
    def __init__(self, path: Path, *, clock: Callable[[], datetime] = now_kst) -> None:
        self.path = path
        self._clock = clock

    @property
    def active(self) -> bool:
        return self.path.exists()

    def reason(self) -> str:
        try:
            text = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        return text.splitlines()[-1] if text else "(사유 없음 - 수동으로 만든 파일)"

    def clear(self) -> str | None:
        """킬스위치를 끈다 (사람의 /resume 명령 전용). 꺼져 있었으면 None, 아니면 마지막 사유."""
        if not self.active:
            return None
        reason = self.reason()
        self.path.unlink(missing_ok=True)
        log.warning("킬스위치 해제 (사람의 명령): 마지막 사유 %s", reason)
        return reason

    def trip(self, reason: str) -> None:
        """킬스위치를 켠다. 이미 켜져 있으면 사유만 덧붙인다."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = f"{self._clock():%Y-%m-%d %H:%M:%S %Z} {reason}\n"
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line)
        log.critical("킬스위치 작동: %s (해제하려면 원인 확인 후 %s 삭제)", reason, self.path)
