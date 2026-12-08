"""설정 로딩.

- 일반 설정: YAML (`config/settings.yaml`) → `AppConfig`
- 비밀값: 환경변수 / `.env` → `Secrets`  (YAML 에는 비밀값을 두지 않는다)
"""

from __future__ import annotations

from decimal import Decimal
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


class CostConfig(BaseModel):
    commission_rate: Decimal = Field(Decimal("0.00015"), ge=0, lt=1)
    sell_tax_rate: Decimal = Field(Decimal("0"), ge=0, lt=1)
    slippage_bps: Decimal = Field(Decimal("5"), ge=0, le=1000)


def _default_costs() -> dict[str, CostConfig]:
    return {
        # 국내: 수수료 0.015% (추정), 증권거래세 0.20% (2026년 기준 추정 — 확인 필요)
        "KRW": CostConfig(commission_rate=Decimal("0.00015"), sell_tax_rate=Decimal("0.0020"), slippage_bps=Decimal("5")),
        # 미국: 수수료 0.1% (추정), SEC fee 등은 무시
        "USD": CostConfig(commission_rate=Decimal("0.001"), sell_tax_rate=Decimal("0"), slippage_bps=Decimal("5")),
    }


class BacktestConfig(BaseModel):
    """백테스트 기본값. 통화별로 초기 현금과 비용을 둔다."""

    initial_cash: dict[str, Decimal] = Field(
        default_factory=lambda: {"KRW": Decimal(10_000_000), "USD": Decimal(10_000)}
    )
    costs: dict[str, CostConfig] = Field(default_factory=_default_costs)

    def cash_for(self, currency: str) -> Decimal:
        if currency not in self.initial_cash:
            raise ConfigError(f"backtest.initial_cash 에 {currency} 가 없습니다")
        return self.initial_cash[currency]

    def costs_for(self, currency: str) -> CostConfig:
        return self.costs.get(currency, CostConfig())


class RiskConfig(BaseModel):
    """주문 전 리스크 규칙 (docs/DESIGN.md 7장). 비율은 평가자산(equity) 대비."""

    max_order_pct: Decimal = Field(Decimal("0.10"), gt=0, le=1)  # 매수 1건 한도
    max_position_pct: Decimal = Field(Decimal("0.20"), gt=0, le=1)  # 종목당 보유 한도
    max_gross_pct: Decimal = Field(Decimal("0.90"), gt=0, le=1)  # 총 투자 비중 한도
    daily_loss_pct: Decimal = Field(Decimal("0.02"), gt=0, lt=1)  # 당일 손실이 이만큼이면 신규 매수 중단
    max_orders_per_minute: int = Field(20, ge=1)
    max_orders_per_day: int = Field(200, ge=1)
    max_price_deviation_pct: Decimal = Field(Decimal("0.05"), gt=0, lt=1)  # 지정가 fat-finger
    # 1억 원 이상은 토스가 confirmHighValueOrder 를 요구 → 그 아래로 제한
    max_order_value: dict[str, Decimal] = Field(
        default_factory=lambda: {"KRW": Decimal(99_000_000), "USD": Decimal(70_000)}
    )
    # 이 경고가 붙은 종목은 주문 안 함. '*' 로 끝나면 접두사 일치
    block_warnings: list[str] = Field(
        default_factory=lambda: ["LIQUIDATION_TRADING", "INVESTMENT_WARNING", "INVESTMENT_RISK", "OVERHEATED", "VI_*"]
    )
    max_consecutive_errors: int = Field(5, ge=1)  # 연속 오류가 이만큼이면 킬스위치


class NotifyConfig(BaseModel):
    """텔레그램 알림. 토큰·chat_id 는 .env (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)."""

    telegram: bool = True  # .env 에 토큰과 chat_id 가 있을 때만 실제로 동작
    commands: bool = True  # /status /positions /stop /resume /report 명령 받기


class OpsConfig(BaseModel):
    """장시간 운영(페이퍼·실거래 공통)."""

    stale_bar_minutes: int = Field(10, ge=1)  # 장중에 이 시간(+봉 주기) 넘게 새 봉이 없으면 알림
    cancel_open_on_kill: bool = True  # 킬스위치가 켜지면 미체결 주문 전부 취소
    backup_keep: int = Field(7, ge=0)  # 장 마감 후 DB 백업을 몇 개 남길지 (0 = 백업 안 함)


class LiveConfig(BaseModel):
    """실거래 (M6). **실제 돈이 움직인다.** enabled 와 실행 옵션 --i-understand-real-money 둘 다 있어야 시작한다.

    한도는 risk 설정과 겹치면 더 작은 쪽을 쓴다. 금액은 통화별.
    """

    enabled: bool = False
    # 봇 장부의 초기 현금 = 봇이 쓸 수 있는 돈 (계좌의 나머지 돈·보유 종목은 건드리지 않는다)
    budget: dict[str, Decimal] = Field(default_factory=lambda: {"KRW": Decimal(1_000_000), "USD": Decimal(700)})
    # 1건 금액 상한. 통화가 없으면 예산과 같다 (예산 안에서만 쓰므로 따로 제한하지 않음)
    max_order_value: dict[str, Decimal] = Field(default_factory=dict)
    max_orders_per_day: int = Field(10, ge=1)
    # 실거래에서 risk 의 비율 한도를 대신한다 (봇 예산 대비). 1 = 예산 전부까지
    max_order_pct: Decimal = Field(Decimal(1), gt=0, le=1)
    max_position_pct: Decimal = Field(Decimal(1), gt=0, le=1)
    max_symbols: int = Field(2, ge=1)
    # 시장가 대신 '즉시 체결되는 지정가': 매수는 현재가 +0.3%, 매도는 -0.3% (호가 단위 맞춤)
    limit_slippage_bps: Decimal = Field(Decimal(30), ge=0, le=500)
    reconcile_confirm: int = Field(2, ge=1)  # 같은 잔고 불일치가 연속 N번이면 킬스위치

    def budget_for(self, currency: str) -> Decimal:
        try:
            return self.budget[currency]
        except KeyError:
            raise ConfigError(f"live.budget 에 {currency} 금액이 없습니다") from None

    def order_cap_for(self, currency: str) -> Decimal:
        """1건 금액 상한: 따로 정하지 않았으면 예산."""
        return self.max_order_value.get(currency) or self.budget_for(currency)


class AppConfig(BaseModel):
    mode: Mode = "paper"
    data_dir: Path = Path("data")
    log_level: str = "INFO"
    toss: TossConfig = Field(default_factory=TossConfig)
    history: HistoryConfig = Field(default_factory=HistoryConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    ops: OpsConfig = Field(default_factory=OpsConfig)
    live: LiveConfig = Field(default_factory=LiveConfig)

    @property
    def kill_switch_path(self) -> Path:
        return self.data_dir / "KILL"

    @property
    def token_cache_path(self) -> Path:
        return self.data_dir / "token.json"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "stockbot.db"

    @property
    def market_db_path(self) -> Path:
        """모델 학습용 시장 데이터 (지수·수급·랭킹, M7). 거래 DB 와 분리."""
        return self.data_dir / "market.db"

    @property
    def heartbeat_path(self) -> Path:
        """운영 루프가 매 주기 갱신한다. Docker HEALTHCHECK 가 수정 시각을 본다."""
        return self.data_dir / "heartbeat"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backup"


class Secrets(BaseSettings):
    """`.env` 또는 환경변수에서 읽는 비밀값. 값은 로그에 남기지 않는다."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    toss_client_id: str = ""
    toss_client_secret: SecretStr = SecretStr("")
    toss_account_seq: int | None = None
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_id: int | None = None

    @field_validator("toss_client_id", mode="before")
    @classmethod
    def _strip_id(cls, v: object) -> object:
        # FAQ: 앞뒤 공백·줄바꿈이 섞이면 invalid_client 가 난다.
        return v.strip() if isinstance(v, str) else v

    @field_validator("toss_client_secret", "telegram_bot_token", mode="before")
    @classmethod
    def _strip_secret(cls, v: object) -> object:
        if isinstance(v, SecretStr):
            v = v.get_secret_value()
        return v.strip() if isinstance(v, str) else v

    @field_validator("toss_account_seq", "telegram_chat_id", mode="before")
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
