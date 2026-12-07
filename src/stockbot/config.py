"""설정 로딩.

- 일반 설정: YAML (`config/settings.yaml`) → `AppConfig`
- 비밀값: 환경변수 / `.env` → `Secrets`  (YAML 에는 비밀값을 두지 않는다)
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Mode = Literal["check", "backtest", "paper", "live"]


class ConfigError(Exception):
    """설정 파일/환경변수 문제."""


class TossConfig(BaseModel):
    base_url: str = "https://openapi.tossinvest.com"
    ws_url: str = "wss://openapi-ws.tossinvest.com/ws/v1"
    timeout_seconds: float = Field(10.0, gt=0)
    max_retries: int = Field(3, ge=0, le=10)
    rate_limit_safety_factor: float = Field(0.7, gt=0, le=1)
    token_refresh_margin_seconds: int = Field(1800, ge=60, le=43200)


class HistoryConfig(BaseModel):
    """sync-data 에서 --since 를 생략했을 때 받을 기간."""

    daily_lookback_days: int = Field(1825, ge=1)  # 일봉 기본 5년
    minute_lookback_days: int = Field(30, ge=1)  # 1분봉 기본 30일 (국내 1분봉은 2022-11-23 이후만 제공)


class AppConfig(BaseModel):
    mode: Mode = "paper"
    data_dir: Path = Path("data")
    log_level: str = "INFO"
    toss: TossConfig = Field(default_factory=TossConfig)
    history: HistoryConfig = Field(default_factory=HistoryConfig)

    @property
    def token_cache_path(self) -> Path:
        return self.data_dir / "token.json"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "stockbot.db"


class Secrets(BaseSettings):
    """`.env` 또는 환경변수에서 읽는 비밀값. 값은 로그에 남기지 않는다."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    toss_client_id: str = ""
    toss_client_secret: SecretStr = SecretStr("")
    toss_account_seq: int | None = None

    @field_validator("toss_client_id", mode="before")
    @classmethod
    def _strip_id(cls, v: object) -> object:
        # FAQ: 앞뒤 공백·줄바꿈이 섞이면 invalid_client 가 난다.
        return v.strip() if isinstance(v, str) else v

    @field_validator("toss_client_secret", mode="before")
    @classmethod
    def _strip_secret(cls, v: object) -> object:
        if isinstance(v, SecretStr):
            v = v.get_secret_value()
        return v.strip() if isinstance(v, str) else v

    @field_validator("toss_account_seq", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    def require_credentials(self) -> None:
        missing = []
        if not self.toss_client_id:
            missing.append("TOSS_CLIENT_ID")
        if not self.toss_client_secret.get_secret_value():
            missing.append("TOSS_CLIENT_SECRET")
        if missing:
            raise ConfigError(f"환경변수가 비어 있습니다: {', '.join(missing)} (.env.example 참고)")


def load_config(path: Path | None) -> AppConfig:
    """YAML 설정을 읽는다. path 가 None 이면 기본값."""
    if path is None:
        return AppConfig()
    if not path.exists():
        raise ConfigError(f"설정 파일이 없습니다: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"설정 파일 YAML 오류: {path}: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"설정 파일 최상위는 매핑이어야 합니다: {path}")
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(f"설정 값 오류: {path}\n{e}") from e


def load_secrets(env_file: Path | None = Path(".env")) -> Secrets:
    try:
        if env_file is None:
            return Secrets(_env_file=None)  # type: ignore[call-arg]
        return Secrets(_env_file=env_file)  # type: ignore[call-arg]
    except ValidationError as e:
        raise ConfigError(f"환경변수 값 오류:\n{e}") from e
