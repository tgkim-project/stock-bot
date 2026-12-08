"""전략 설정 YAML → Strategy 인스턴스.

    name: sma_kr            # 주문 ID 접두사로도 쓰인다 (영문/숫자/_ 1~16자)
    strategy: sma_cross     # 등록된 키, 또는 "패키지.모듈:클래스"
    timeframe: 1d           # 1d 또는 1m, 3m, 5m, 10m, 15m, 30m, 60m ...
    symbols: ["005930", "000660"]   # ⚠ 종목 코드는 반드시 따옴표로
    params: {fast: 5, slow: 20, weight: 0.1}

YAML 은 따옴표 없는 000660 을 8진수 숫자(432)로 읽는다. 그래서 문자열이 아닌 종목은 오류로 막는다.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from stockbot.data.bars import Timeframe, parse_timeframe
from stockbot.strategy.base import IntradaySpec, Strategy, StrategyError
from stockbot.strategy.sma_cross import SmaCross

REGISTRY: dict[str, type[Strategy]] = {SmaCross.key: SmaCross}

NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,16}$")
SYMBOL_RE = re.compile(r"^[A-Za-z0-9.\-]{1,20}$")


class StrategySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    strategy: str
    timeframe: str = "1d"
    symbols: list[Any] = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)
    intraday: IntradaySpec = Field(default_factory=IntradaySpec)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME_RE.match(v):
            raise ValueError("name 은 영문/숫자/_ 1~16자여야 합니다 (주문 ID 접두사로 쓰임)")
        return v

    @field_validator("timeframe")
    @classmethod
    def _tf(cls, v: str) -> str:
        parse_timeframe(str(v))
        return str(v).strip().lower()

    @field_validator("symbols")
    @classmethod
    def _symbols(cls, v: list[Any]) -> list[str]:
        out: list[str] = []
        for s in v:
            if not isinstance(s, str):
                raise ValueError(
                    f"종목 {s!r} 이 문자열이 아닙니다. YAML 에서 종목 코드는 따옴표로 감싸세요 "
                    f'(예: "000660"). 따옴표가 없으면 000660 이 숫자 432 로 읽힙니다.'
                )
            s = s.strip().upper()
            if not SYMBOL_RE.match(s):
                raise ValueError(f"잘못된 종목 코드: {s!r}")
            if s in out:
                raise ValueError(f"종목이 중복됐습니다: {s}")
            out.append(s)
        return out

    @property
    def tf(self) -> Timeframe:
        return parse_timeframe(self.timeframe)


def resolve_class(ref: str) -> type[Strategy]:
    if ref in REGISTRY:
        return REGISTRY[ref]
    if ":" not in ref:
        known = ", ".join(sorted(REGISTRY))
        raise StrategyError(f"알 수 없는 전략: {ref!r} (등록된 전략: {known}, 또는 '모듈:클래스')")
    module_name, _, cls_name = ref.partition(":")
    try:
        module = importlib.import_module(module_name)
    except ImportError as e:
        raise StrategyError(f"전략 모듈을 불러올 수 없습니다: {module_name} ({e})") from e
    cls = getattr(module, cls_name, None)
    if not (isinstance(cls, type) and issubclass(cls, Strategy)):
        raise StrategyError(f"{ref} 는 Strategy 하위 클래스가 아닙니다")
    return cls


def build_strategy(spec: StrategySpec) -> Strategy:
    cls = resolve_class(spec.strategy)
    strategy = cls(spec.name, spec.symbols, spec.tf, spec.params)
    strategy.intraday = spec.intraday
    return strategy


def load_spec(path: Path) -> StrategySpec:
    if not path.exists():
        raise StrategyError(f"전략 파일이 없습니다: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise StrategyError(f"전략 파일 YAML 오류: {path}: {e}") from e
    if not isinstance(raw, dict):
        raise StrategyError(f"전략 파일 최상위는 매핑이어야 합니다: {path}")
    try:
        return StrategySpec.model_validate(raw)
    except ValidationError as e:
        raise StrategyError(f"전략 설정 오류: {path}\n{e}") from e


def load_strategy(path: Path) -> Strategy:
    return build_strategy(load_spec(path))
