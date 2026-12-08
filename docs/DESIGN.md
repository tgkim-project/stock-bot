# stock-bot 설계 문서

토스증권 Open API 기반 주식 자동매매 봇 설계 (v0.1, 2026-12-07)

> 기준 API 문서: Toss Securities Open API **v1.2.32** (`openapi.tossinvest.com/openapi-docs/latest/openapi.json`), overview.md, faq.md.
> 한도·필드는 사전 공지 없이 바뀔 수 있으므로 구현 시점에 공식 문서를 다시 확인한다.

---

## 1. 목표와 범위

| 항목 | 내용 |
|---|---|
| 대상 시장 | 국내(KRX+NXT 통합, SOR) 우선, 미국 주식은 2단계 |
| 매매 주기 | 분봉(1m) ~ 일봉(1d) 기반 전략 (초단타·HFT는 범위 밖 — 주문 TPS 10/s, 어뷰징 제한 때문) |
| 실행 모드 | `backtest` → `paper` → `live` 3단계. **토스는 모의투자 서버가 없으므로 paper 모드는 자체 구현** |
| 운영 형태 | 단일 계좌, 단일 프로세스(asyncio), 고정 IP 서버에서 상시 구동 |
| 비목표 | 다중 사용자 서비스, 시세 재배포 (약관상 본인 매매 목적 외 이용·제3자 배포 금지) |

## 2. API 제약사항 → 설계 결정

설계의 대부분은 아래 API 특성에서 나온다.

| API 특성 | 설계 결정 |
|---|---|
| **클라이언트당 유효 토큰 1개**. 새로 발급하면 기존 토큰 즉시 `401 token-revoked` | `TokenManager` 단일 인스턴스가 토큰을 소유. 여러 프로세스를 띄우지 않는다. 토큰은 파일 캐시(+락)에 저장해 재시작 시 재사용 |
| 토큰 `expires_in` = 86400초(24h), 만료 시 WS도 `auth-revoked`로 끊김 | 만료 30분 전 선제 갱신 → REST 헤더 교체 + WS 재연결/재구독 |
| **허용 IP 등록 필수** (미등록 IP는 403) | 고정 공인 IP가 있는 환경에서만 구동 (VPS 또는 고정 IP 회선) |
| 모의투자 환경 없음 | `Broker` 인터페이스 뒤에 `PaperBroker`를 두고 실시세로 가상 체결 |
| 그룹별 TPS 한도 (ORDER 10/s, ORDER_INFO 6/s·09:00~09:10 3/s, ACCOUNT 1/s, MARKET_DATA 15/s, CHART 20/s 등) | 그룹별 토큰버킷 RateLimiter. 응답 헤더 `X-RateLimit-Remaining` 으로 동적 감속, 429면 `Retry-After` 준수 |
| 짧은 시간 대량 주문 시 **어뷰징 판정 → 매매 제한** (FAQ) | 리스크 규칙에 "분당/일간 주문 건수 상한" 추가 (API 한도보다 훨씬 낮게) |
| `clientOrderId` 멱등키 (10분 유효, ≤36자, `[A-Za-z0-9_-]`) | 모든 주문에 클라이언트가 ID 생성. 응답 유실 시 **같은 ID·같은 내용으로만** 재시도 |
| `409 opposite-pending-order-exists` (같은 종목 반대방향 미체결 존재 시 거부) | OMS가 종목별 미체결을 추적, 반대 주문 전에 기존 미체결 취소 완료를 기다림 |
| 1억 이상 주문은 `confirmHighValueOrder=true` 필요 | 봇은 이 플래그를 **절대 자동으로 켜지 않음** → 1억 이상 주문은 리스크 단계에서 차단 |
| WS 시세(`trade`/`orderbook`)는 **LOSSY**, 주문 이벤트(`personal:order`)는 세션 내 LOSSLESS, 재연결 시 유실분 재전송 없음 | 재연결 후 `GET /orders`(OPEN·CLOSED)로 반드시 재동기화. 시세는 "최신 상태" 용도로만 쓰고, 봉 데이터는 REST 캔들을 정본으로 |
| WS: 계정당 동시 연결 2개, 연결당 구독 100건, 구독은 **full-replace** | WS 연결 1개만 사용(나머지 1개는 디버깅용 여유). `SubscriptionManager`가 전체 구독 목록을 들고 매번 통째로 선언 |
| WS: 클라이언트 → 서버 수신이 180초 없으면 끊김 | 60초마다 `PING` 송신 |
| 캔들 interval은 `1m`, `1d`만, 요청당 최대 200개, 1분봉은 국내 2022-11-23 이후 | 3분·5분 등은 1분봉 리샘플링. 백테스트용 과거 데이터는 로컬 DB에 증분 수집 |
| 국내 주문은 계좌 거래소 설정이 통합(SOR)일 때만 가능 | 시작 시 점검 항목(체크리스트)에 포함 |
| 미국 주식은 자동환전 없음 | 미국 단계에서 USD 매수가능금액을 별도 추적 |

## 3. 전체 아키텍처

```
                         ┌──────────────────────────── stock-bot (단일 프로세스, asyncio) ────────────────────────────┐
                         │                                                                                             │
  토스 REST  ◀──────────▶│  toss/ (API 클라이언트)                                                                     │
  토스 WS    ◀──────────▶│   TokenManager · RateLimiter · RestClient · WsClient                                        │
                         │          │                         │                                                        │
                         │          ▼                         ▼                                                        │
                         │   ┌─────────────┐          ┌──────────────┐                                                 │
                         │   │ MarketData  │          │ Broker       │◀── TossBroker / PaperBroker / BacktestBroker    │
                         │   │ (캔들·틱·호가)│          │ (주문·잔고 추상화)│                                                 │
                         │   └──────┬──────┘          └──────▲───────┘                                                 │
                         │          │ BarEvent/TickEvent     │ place/cancel          OrderEvent(체결·거부)             │
                         │          ▼                        │                              │                          │
                         │   ┌─────────────┐  Signal  ┌──────┴───────┐  Order   ┌───────────┴──┐                       │
                         │   │ Strategy(s) │─────────▶│ RiskManager  │─────────▶│ OrderManager │                       │
                         │   └─────────────┘          └──────────────┘          │ (OMS·상태머신)│                       │
                         │          ▲                        ▲                  └──────┬───────┘                       │
                         │          │                        │                         │                               │
                         │   ┌──────┴────────────────────────┴─────────────────────────▼──────┐                        │
                         │   │ Portfolio (포지션·현금·손익)  ◀── 주기적 /holdings 동기화         │                        │
                         │   └────────────────────────────────────────────────────────────────┘                        │
                         │                                                                                             │
                         │   Scheduler(장 캘린더)   Storage(SQLite)   Notifier(텔레그램)   KillSwitch                  │
                         └─────────────────────────────────────────────────────────────────────────────────────────────┘
```

핵심 원칙:

1. **전략은 주문을 직접 내지 않는다.** 전략은 `Signal`(목표 포지션/의도)만 내고, 리스크 → OMS를 거쳐야만 주문이 된다.
2. **Broker 인터페이스 하나로 backtest / paper / live를 교체**한다. 전략·리스크·OMS 코드는 모드와 무관하게 동일.
3. **브로커(토스)가 진실의 원천.** 로컬 상태는 캐시일 뿐이며 시작 시·재연결 시·주기적으로 대사(reconcile)한다.
4. **불확실하면 멈춘다.** 상태를 알 수 없는 주문이 있거나 대사 불일치가 나면 신규 주문을 중단하고 알린다.

## 4. 기술 스택

| 영역 | 선택 | 이유 |
|---|---|---|
| 언어 | Python 3.12+ | 데이터·백테스트 생태계, 비동기 지원 |
| HTTP / WS | `httpx` (async), `websockets` | 표준적, 헤더 지정 WS 핸드셰이크 지원 |
| 모델·설정 | `pydantic` v2, `pydantic-settings` | API 응답 검증, `.env`·YAML 설정 |
| 데이터 처리 | `pandas` (또는 `polars`) | 지표 계산·리샘플링 |
| 저장소 | SQLite (WAL) → 필요 시 PostgreSQL | 단일 프로세스엔 충분, 파일 하나로 백업 쉬움 |
| 금액 계산 | `decimal.Decimal` | API가 가격·수량을 문자열 decimal로 주고받음. float 금지 |
| 알림 | Telegram Bot API | 체결·오류 알림 + `/stop` 킬스위치 명령 |
| 테스트 | `pytest`, `pytest-asyncio`, `respx`(HTTP 모킹) | |
| 패키징 | `venv` + `pip` + `pyproject.toml` (개발 환경: Python 3.13) | 추가 도구 없이 표준 방식 |
| 배포 | Docker (Linux VPS, 고정 IP) | 허용 IP 요건 |

## 5. 디렉터리 구조

```
stock-bot/
├─ pyproject.toml
├─ .env.example                # TOSS_CLIENT_ID, TOSS_CLIENT_SECRET, TOSS_ACCOUNT_SEQ, TELEGRAM_* (실제 .env는 gitignore)
├─ config/
│  ├─ settings.yaml            # 모드, 리스크 한도, 스케줄
│  └─ strategies/
│     └─ sma_cross.yaml        # 전략별 파라미터·종목
├─ src/stockbot/
│  ├─ main.py                  # CLI: stockbot backtest|paper|live|sync-data|check
│  ├─ config.py
│  ├─ app.py                   # 조립(DI) + 이벤트 루프 + 종료 처리
│  ├─ events.py                # BarEvent, TickEvent, Signal, OrderEvent, FillEvent
│  ├─ toss/                    # ── 토스 API 전용 계층 (다른 모듈은 여기를 직접 import 하지 않음)
│  │  ├─ auth.py               # TokenManager
│  │  ├─ ratelimit.py          # 그룹별 토큰버킷
│  │  ├─ http.py               # 재시도·에러 매핑·requestId 로깅
│  │  ├─ rest.py               # 엔드포인트 래퍼 (market, stocks, calendar, accounts, holdings, orders, ...)
│  │  ├─ ws.py                 # WsClient + SubscriptionManager + PING
│  │  ├─ models.py             # pydantic 모델
│  │  └─ errors.py             # 에러코드 → 예외 클래스
│  ├─ broker/
│  │  ├─ base.py               # Broker 프로토콜
│  │  ├─ toss_broker.py
│  │  ├─ paper_broker.py
│  │  └─ backtest_broker.py
│  ├─ data/
│  │  ├─ market_data.py        # 실시간 피드 → BarEvent
│  │  ├─ bars.py               # 1m 집계·리샘플링
│  │  ├─ history.py            # 캔들 증분 수집(200개 페이지네이션) → DB
│  │  └─ calendar.py           # 장 운영 시간·휴장일
│  ├─ strategy/
│  │  ├─ base.py
│  │  └─ sma_cross.py          # 예제 전략 (동작 검증용, 수익 목적 아님)
│  ├─ risk/
│  │  ├─ rules.py
│  │  ├─ manager.py
│  │  └─ kill_switch.py
│  ├─ oms/
│  │  ├─ order_manager.py
│  │  ├─ state.py              # 주문 상태머신
│  │  └─ reconciler.py
│  ├─ portfolio/portfolio.py
│  ├─ backtest/
│  │  ├─ engine.py
│  │  └─ metrics.py            # 수익률, MDD, 샤프, 승률, 회전율
│  ├─ notify/telegram.py
│  └─ storage/
│     ├─ db.py
│     └─ migrations/
└─ tests/
   ├─ unit/
   ├─ integration/             # respx로 토스 응답 모킹
   └─ fixtures/                # 실제 API 응답 샘플(JSON)
```

## 6. 모듈 상세

### 6.1 `toss/` — API 클라이언트 계층

**TokenManager**
- `POST /oauth2/token` (form-urlencoded, `grant_type=client_credentials`).
- 토큰 + 만료시각을 `data/token.json`에 저장(권한 600), 재시작 시 남은 수명이 충분하면 재사용 → 불필요한 재발급으로 자기 자신을 무효화하는 일을 막는다.
- 만료 30분 전 갱신. 갱신 시 `token_refreshed` 이벤트 발행 → WsClient가 재연결.
- `401 token-revoked`를 받으면 "다른 곳에서 토큰을 발급했다"는 뜻이므로 **즉시 알림 + 신규 주문 중단** 후 재발급 1회 시도.

**RateLimiter**
- 엔드포인트 → 그룹 매핑 테이블(`ORDER`, `ORDER_INFO`, `ORDER_HISTORY`, `MARKET_DATA`, `MARKET_DATA_CHART`, `ACCOUNT`, `ASSET`, `STOCK`, `MARKET_INFO` …).
- 그룹별 async 토큰버킷. 기본값은 문서 한도의 70%로 보수적으로 설정.
- 09:00~09:10 KST에는 `ORDER_INFO`를 3/s로 자동 하향.
- 응답의 `X-RateLimit-Limit`을 읽어 버킷 크기를 동적으로 갱신.

**HTTP 클라이언트 / 재시도 정책**

| 상황 | 처리 |
|---|---|
| 조회(GET) 실패: 429 / 5xx / 네트워크 | `Retry-After` 또는 지수 백오프(1→2→4s, jitter), 최대 3회 |
| `POST /orders` 네트워크 타임아웃 | **같은 `clientOrderId`·같은 본문으로만** 재시도 (10분 이내). `409 request-in-progress`면 대기 후 재시도 |
| `POST /orders` 4xx 비즈니스 에러 | 재시도 안 함. 예외로 변환해 OMS에 전달 |
| `500 maintenance` | 점검 모드 진입: 주문 중단, 주기적 헬스체크 |
| 모든 에러 | `requestId`(=`X-Request-Id`)를 로그에 남김 (CS 문의용) |

**WsClient**
- `wss://openapi-ws.tossinvest.com/ws/v1`, `Authorization: Bearer` 헤더.
- `SubscriptionManager`가 원하는 구독 집합을 보관하고 변경 시 **배열 전체**를 재선언(선언 빈도 5/s 이하로 디바운스).
- 구독: `trade:kr`(전략 대상 종목), `personal:order`(계좌번호), 필요 시 `orderbook:kr`.
- 60초 PING, 끊기면 지수 백오프 재연결 → 재구독 → **OMS 재동기화 트리거**.
- `rejected[]` 항목은 구독 목록에서 제거하고 경고 (계속 넣으면 매번 다시 거부됨).
- `personal:order` 메시지는 큐에 넣고 즉시 반환 (수신이 2초 이상 막히면 서버가 연결을 끊음).

### 6.2 `broker/` — 브로커 추상화

```python
class Broker(Protocol):
    async def get_cash(self, currency: str) -> Decimal: ...            # GET /buying-power
    async def get_positions(self) -> list[Position]: ...               # GET /holdings
    async def get_open_orders(self) -> list[BrokerOrder]: ...          # GET /orders?status=OPEN
    async def get_order(self, order_id: str) -> BrokerOrder: ...       # GET /orders/{id}
    async def place_order(self, req: OrderRequest) -> BrokerOrder: ... # POST /orders
    async def modify_order(self, order_id: str, price, qty) -> BrokerOrder: ...
    async def cancel_order(self, order_id: str) -> BrokerOrder: ...
    async def sellable_quantity(self, symbol: str) -> Decimal: ...
    def order_events(self) -> AsyncIterator[OrderEvent]: ...           # WS personal:order
```

- **TossBroker**: 실거래. `toss/`만 사용.
- **PaperBroker**: 실시세(WS trade/REST 현재가)로 가상 체결. 지정가는 체결가가 가격을 통과하면 체결, 시장가는 최우선호가 + 슬리피지 가정. 수수료는 `GET /commissions`의 `commissionRate`, 매도 시 거래세 반영. 가상 잔고는 DB에 저장.
- **BacktestBroker**: 과거 봉 기반 체결 시뮬레이션 (다음 봉 시가 체결 기본, look-ahead 방지).

### 6.3 `data/` — 시장 데이터

- 정본 봉 데이터는 **REST 캔들** (`GET /candles?interval=1m|1d`). WS 틱은 LOSSY이므로 실시간 "현재 봉 미리보기"와 손절 감시 용도로만 사용.
- 1분봉 확정 방식: 매 분 +2초에 해당 종목 직전 1분봉을 REST로 조회해 확정 → `BarEvent` 발행. (FAQ: `1m` timestamp는 봉 **종료** 시각, 진행 중 봉은 값이 바뀜)
- 종목 수 × 분당 1회 = `MARKET_DATA_CHART`(20/s) 한도 내에서 수십 종목까지 무리 없음.
- `history.py`: 백테스트용 과거 데이터 증분 수집. `before` 커서로 200개씩 페이지네이션, DB에 upsert.
  - 원본 주기(`1m`, `1d`)만 저장하고 수정주가(`adjusted=true`) 기준.
  - 진행 중인 봉은 저장하지 않음 (1m: 종료 시각이 미래, 1d: 거래일이 오늘 이후).
  - 증분 수집 시 마지막 저장 구간과 N개(1m 30개, 1d 5개)를 겹쳐 다시 받아 덮어씀 → 늦게 반영된 체결 보정.
  - **수정주가 변경 감지**: 겹친 구간 중 가장 오래된 봉의 종가가 저장값과 다르면(액면분할·배당락 등) 그 종목·주기를 지우고 전체 재수집. 분할 전후 가격이 한 시계열에 섞이는 것을 막는다.
  - 과거 구간을 끝까지 받은 뒤에만 `sync_state.complete_since` 기록 → 중간에 끊기면 다음 실행 때 이어서 백필.
- `calendar.py`: `GET /market-calendar/KR`로 당일 세션(`preMarket`/`regularMarket`/`afterMarket`) 시간 로드. `integrated == null`이면 휴장 → 봇 대기.

### 6.4 `strategy/` — 전략

```python
class Strategy(ABC):
    name: str
    symbols: list[str]
    timeframe: str                       # "1m", "5m", "1d" ...
    def on_start(self, ctx: StrategyContext) -> None: ...
    def on_bar(self, bar: Bar, ctx: StrategyContext) -> list[Signal]: ...
    def on_fill(self, fill: Fill, ctx: StrategyContext) -> None: ...

@dataclass
class Signal:
    symbol: str
    target_weight: Decimal | None        # 목표 비중 (권장)
    target_qty: Decimal | None           # 또는 목표 수량
    reason: str                          # 로그·알림용
    order_type: Literal["LIMIT", "MARKET"] = "LIMIT"
    limit_price: Decimal | None = None
```

- 전략은 **목표 포지션**을 말하고, 현재 포지션과의 차이를 주문으로 바꾸는 건 OMS 몫. → 재시작·부분체결에도 상태가 꼬이지 않는다.
- `StrategyContext`는 읽기 전용(포지션, 현금, 과거 봉 조회)만 제공.
- 전략 파라미터·종목은 `config/strategies/*.yaml`. 같은 코드가 백테스트·페이퍼·실거래에서 돈다.
- 첫 전략은 동작 검증용 예제(이동평균 교차)로 두고, 실제 전략은 백테스트로 검증한 뒤 추가.

### 6.5 `risk/` — 리스크 관리 (주문 전 필수 관문)

모든 주문 후보는 아래 규칙을 **전부** 통과해야 OMS로 간다. 하나라도 걸리면 주문 취소 + 로그 + 알림.

| 규칙 | 기본값(예시, 설정으로 조정) |
|---|---|
| 종목 화이트리스트 | 설정 파일에 등록된 종목만 |
| 1회 주문 금액 상한 | 총자산의 10% 그리고 절대값 상한 (1억 미만 강제 — `confirmHighValueOrder` 사용 안 함) |
| 종목당 최대 비중 | 20% |
| 총 투자 비중 상한 | 90% (현금 버퍼) |
| 일일 손실 한도 | 총자산의 -2% 도달 시 신규 진입 중단 (+선택: 전량 청산) |
| 주문 빈도 제한 | 분당 20건, 일간 200건 (어뷰징 판정 회피용, API 한도와 별개) |
| 매수 유의 종목 차단 | `GET /stocks/{symbol}/warnings` — 투자경고/위험, 단기과열, 정리매매, VI 발동 시 매수 금지 |
| 거래정지 확인 | `krxTradingSuspended`·`nxtTradingSuspended` |
| 가격 범위 | `GET /price-limits` 상·하한가 밖 주문 차단, 지정가는 호가단위로 반올림 |
| 매수가능금액 / 매도가능수량 | `GET /buying-power`, `GET /sellable-quantity` 사전 확인 |
| 가격 이상치 | 직전가 대비 ±N% 넘게 벗어난 지정가 차단 (팻핑거 방지) |
| 장 시간 | 설정한 세션(기본: 정규장만) 외 주문 차단, 장 시작 직후 N분·마감 직전 N분 진입 금지 옵션 |

**KillSwitch** — 아래 중 하나로 발동, 발동 시 신규 주문 전면 중단 + (옵션) 미체결 전량 취소:
- 텔레그램 `/stop` 명령, 또는 `data/KILL` 파일 생성
- 일일 손실 한도 도달
- 대사(reconcile) 불일치, `UNKNOWN` 상태 주문 발생, `token-revoked`
- 연속 N회 주문 에러

해제는 사람이 명시적으로(`/resume`) 해야 한다.

### 6.6 `oms/` — 주문 관리

**주문 상태머신** (로컬 상태 + 토스 `OrderStatus` 매핑)

```
  CREATED ──▶ SUBMITTING ──▶ PENDING ──▶ PARTIAL_FILLED ──▶ FILLED
     │             │            │  │            │
     │ (리스크 거부)  │ 타임아웃     │  └▶ PENDING_CANCEL ─▶ CANCELED
     ▼             ▼            │                     └▶ CANCEL_REJECTED
  BLOCKED       UNKNOWN ──(같은 clientOrderId 재조회/재시도)──▶ 정상 상태로 복귀
                                └▶ PENDING_REPLACE ─▶ REPLACED / REPLACE_REJECTED
                                └▶ REJECTED
```

- 토스 상태값: `PENDING, PENDING_CANCEL, PENDING_REPLACE, PARTIAL_FILLED, FILLED, CANCELED, REJECTED, CANCEL_REJECTED, REPLACE_REJECTED, REPLACED`
- `clientOrderId` 형식: `{전략약어}-{YYMMDDHHMMSS}-{seq}` (≤36자). 주문 전에 DB에 먼저 기록(write-ahead) → 크래시 후에도 추적 가능.
- **목표 포지션 → 주문 변환**: `diff = target_qty - (보유 + 미체결 매수 - 미체결 매도)`. 같은 종목 반대 방향 미체결이 있으면 먼저 취소하고 취소 완료 이벤트를 기다린 뒤 주문 (`409 opposite-pending-order-exists` 방지).
- 지정가 미체결 정책: N초 후 정정(`/modify`) 또는 취소. 정정은 `409 already-*` 응답을 정상 경합으로 처리.
- 체결 정보는 WS `personal:order`가 1차, REST 조회가 보정. REST의 주문 1건은 평균체결가·총체결수량 합산(FAQ)이므로 건별 체결은 WS 이벤트로 기록.

**Reconciler** — 다음 시점에 실행:
1. 봇 시작 시 (기존 미체결·보유 종목 로드, 봇이 모르는 주문은 "외부 주문"으로 표시하고 건드리지 않음)
2. WS 재연결 직후 (`GET /orders?status=OPEN`, `status=CLOSED` 최근분)
3. 5분 주기 (`GET /holdings` vs 로컬 포지션)
4. 장 마감 후 (일일 정산)

불일치 → 브로커 값으로 로컬 수정 + 경고 알림. 설명되지 않는 불일치 → KillSwitch.

### 6.7 `portfolio/`
- 포지션(수량, 평균단가, 평가손익), 현금(KRW/USD), 당일 실현손익.
- 일일 손실 계산의 기준값 = 장 시작 시 총자산 스냅샷.

### 6.8 `storage/` — SQLite 스키마 (요약)

| 테이블 | 주요 컬럼 |
|---|---|
| `bars` | symbol, interval, ts, o, h, l, c, v, PK(symbol, interval, ts) |
| `signals` | id, ts, strategy, symbol, target, reason |
| `orders` | client_order_id(PK), broker_order_id, strategy, symbol, side, type, qty, price, status, created_at, updated_at, last_error |
| `order_events` | id, client_order_id, ts, status, filled_qty, avg_price, raw_json |
| `positions_snapshot` | ts, symbol, qty, avg_price, market_value |
| `equity_daily` | date, start_equity, end_equity, realized_pnl, fees |
| `audit_log` | ts, level, component, message, request_id |

가격·수량은 TEXT(decimal 문자열)로 저장.

### 6.9 `notify/`
- 텔레그램: 체결, 주문 거부, 리스크 차단, KillSwitch, 일일 리포트(장 마감 후 손익·거래 요약).
- 명령: `/status`, `/positions`, `/stop`, `/resume`. 명령은 **본인 chat_id만** 허용.

## 7. 하루 실행 흐름 (국내, 정규장 기준)

```
08:30  기동/점검  토큰 확인 → 계좌 조회(/accounts) → 장 캘린더 → 휴장이면 대기
                  → Reconcile(잔고·미체결) → 전략 워밍업(과거 봉 로드) → WS 연결·구독
09:00  장 시작   (옵션) 첫 N분 진입 금지. ORDER_INFO 한도 3/s 구간 주의
09:0x~15:20      매 분: 1m 봉 확정 → 전략 on_bar → Signal → Risk → OMS → 주문
                  상시: personal:order 체결 처리, 5분마다 Reconcile, 미체결 정정/취소
15:00  마감 직전  (옵션, 전략 YAML intraday) 마감 30분 전 신규 매수 중단, 20분 전 미체결 매수 취소·전량 청산
15:30  장 마감   미체결 정리 → 최종 Reconcile → 일일 리포트 → DB 백업
이후            history 증분 수집(백테스트용) → 대기
```

## 8. 실행 모드와 단계별 출시

| 단계 | 모드 | 통과 기준 |
|---|---|---|
| 0 | `check` | 토큰 발급, 허용 IP, 계좌 조회, 캘린더, WS 연결이 모두 성공 |
| 1 | `backtest` | 수수료·세금·슬리피지 반영 후에도 전략 지표가 기준 충족. 파라미터 과최적화 점검(기간 분할 검증) |
| 2 | `paper` | 최소 2~4주 실시간 구동, 백테스트와 결과 괴리 확인, 무중단·대사 오류 0건 |
| 3 | `live` (소액) | 설정에서 금액 상한을 매우 작게, `live` 모드는 CLI 플래그 `--i-understand-real-money` + 설정 `live.enabled: true` 둘 다 있어야 기동 |
| 4 | `live` | 한도를 단계적으로 상향 |

## 9. 보안·운영

- 비밀값(`client_secret`, 텔레그램 토큰)은 `.env` 또는 OS 비밀 저장소에만. `.gitignore`에 `.env`, `data/`, `*.db`, `token.json` 포함. 로그에 토큰·시크릿 마스킹.
- 저장소가 **public**이므로 커밋 전 비밀값 스캔(pre-commit `detect-secrets` 등) 권장.
- 허용 IP는 봇 서버 IP 하나만 등록.
- 배포: Docker 컨테이너 1개 + 볼륨(`data/`). `restart: unless-stopped`. 재시작돼도 Reconcile로 상태 복구.
- 헬스체크: 마지막 봉 수신 시각, WS 연결 상태, 마지막 Reconcile 결과를 `/status`로 노출. N분 이상 봉 미수신 시 알림.
- 시간: 모든 내부 시각은 timezone-aware(KST/UTC 명시). 서버 NTP 동기화.

## 10. 테스트 전략

- **단위**: RateLimiter, 상태머신 전이, 호가단위 반올림, 리스크 규칙 각각, 목표포지션→주문 변환.
- **통합**: `respx`로 토스 REST 모킹 — 429/`Retry-After`, 타임아웃 후 같은 `clientOrderId` 재시도, `409 opposite-pending-order-exists`, `token-revoked`, WS 재연결 후 재동기화 시나리오.
- **백테스트 회귀**: 고정 데이터셋에서 예제 전략 결과가 변하지 않는지 스냅샷 테스트.
- **실 API 읽기 전용 스모크 테스트**: `check` 모드 (주문 API는 호출하지 않음).

## 11. 구현 순서 (마일스톤)

1. **M1 기반**: 프로젝트 골격, 설정, `toss/` (auth·ratelimit·http·rest 조회 API), `stockbot check`
2. **M2 데이터**: 캔들 수집·저장, 장 캘린더, 리샘플링
3. **M3 백테스트**: Strategy 인터페이스, BacktestBroker, 예제 전략, 성과 지표
   - 구현 메모: 백테스트는 브로커 객체 대신 `BacktestEngine` 이 직접 체결한다 (신호 → 다음 봉 시가 체결, 매도 먼저).
     실시간 경로(M4)에서 같은 `Portfolio`·`CostModel`·`sizing` 을 PaperBroker 가 재사용한다.
     KR 1분봉에는 08:00~20:00 (대체거래소 포함) 봉이 섞여 있으므로 정규장만 쓰려면 전략에서 거를 것.
4. **M4 실시간**: WsClient, MarketData, PaperBroker, Risk, OMS, Portfolio, Reconciler
   - 구현 메모: 실시간 봉은 웹소켓 체결로 만들지 않고 REST 1분봉 폴링(매분 +3초)으로 완성 봉만 쓴다
     (체결 채널은 유실 가능·누적 거래량 없음). 웹소켓 체결은 현재가·페이퍼 체결 기준가로만 쓴다.
   - 페이퍼 상태(초기 현금·주문·체결)는 DB(v2: orders / fills / paper_accounts)에 남고, 시작 시 체결 기록을 재생해 복원한다.
     OMS 장부와 PaperBroker 잔고를 매 주기 대사하고 불일치 시 킬스위치.
   - 일봉 완성 판정은 종목 시장의 현지 날짜 기준 (미국 일봉을 KST 날짜로 판정하던 M2 버그 수정).
   - 미국 장 시간은 캘린더 API 가 없어 뉴욕 평일 09:30~16:00 으로만 판단 (휴장일 미반영).
5. **M5 운영**: 텔레그램, KillSwitch, Docker, 일일 리포트
   - 구현 메모: 알림은 큐에 넣고 백그라운드로 보낸다(실패해도 매매 루프는 계속). 토큰이 URL 에 들어가므로
     텔레그램 오류 메시지에서 URL·원인 체인을 뺀다. 명령은 본인 chat_id 만, 5분 넘은 명령은 무시.
   - 킬스위치 상태 변화(파일·/stop·자동)를 매 주기 감지해 미체결 취소 + 알림. 해제는 /resume 또는 파일 삭제(사람만).
   - 브로커 주문 거부가 연속 `max_consecutive_errors` 회면 킬스위치.
   - "하루"는 시장 현지 날짜 (미국 종목은 뉴욕). 일일 손실 기준 자산·하루 주문 수·일일 리포트 모두 같은 기준
     (M4 는 KST 자정에 미국 장중 기준 자산이 바뀌던 문제가 있었음).
   - 장 열림→닫힘 전환 때 일일 결과를 DB v3 `daily_results` 에 저장·알림하고 sqlite backup API 로 백업.
     설계 6.8 의 `equity_daily` 대신 broker·strategy 별로 저장한다.
   - 장중 봉 끊김 감시: 마지막 봉(또는 장 시작 감지 시각)에서 `stale_bar_minutes + 봉 주기` 분이 지나면 한 번 알림.
   - Docker: python:3.13-slim, 비루트(uid 1000), `data/` 볼륨, heartbeat 파일로 HEALTHCHECK, SIGTERM → 정상 종료.
6. **M6 실거래**: TossBroker 주문 경로, 소액 live
   - 구현 메모: 토스 주문·이벤트에는 clientOrderId 가 없어 주문 생성 응답의 orderId 로 매핑한다. 이벤트가 응답보다
     먼저 올 수 있어 모르는 orderId 이벤트는 2분 보관 후 반영(그래도 모르면 봇 밖 주문으로 본다).
   - 체결 수량·금액·수수료는 누적값 → 직전 반영분과의 차이를 체결 1건으로 낸다. 재시작 시 이전 체결분 비용은 비례 추정.
   - 취소는 새 orderId(취소 주문)를 돌려준다 → 그 이벤트가 오면 원주문을 조회해 확정. 취소 후 원주문을 최대 3번 조회.
   - 전송 오류 분류: 400/422/409(진행 중 제외)/429/401/403/404 → 거부(BrokerRejected),
     409 request-in-progress → 같은 본문 재전송, 5xx·네트워크·idempotency-key-conflict → 결과 불명(UNKNOWN + 킬스위치).
     UNKNOWN 은 열린·당일 주문 중 같은 종목·방향·유형·수량·가격·시각의 주문이 하나뿐이면 그것으로 맞추고,
     10분(멱등 기간)이 지나도록 없으면 들어가지 않은 주문으로 닫는다. 후보가 여럿이면 사람이 확인.
   - OMS 복구 순서 변경: 열린 주문을 먼저 OMS 에 올린 뒤 fetch_order (실거래 브로커가 놓친 체결을 리스너로 보내므로).
   - 시장가 대신 즉시 체결 지정가(현재가 ± live.limit_slippage_bps, 호가 단위, 가격제한폭). 정수 주만.
   - 대사: 현금은 비교하지 않음(계좌 현금 ≠ 봇 예산, T+2). 시작 시 봇 밖 보유분을 기준선으로 빼고, 같은 불일치가
     live.reconcile_confirm 번 연속일 때만 킬스위치 (체결 직후 잔고 반영 지연 대비).
   - 토큰 버킷 부동소수점 오차로 아주 짧은 대기를 반복하던 문제 수정 (가짜 시계 테스트에서 무한 루프로 드러남).
   - 남은 일: 국내 ETF·ETN 호가 단위, 미국 소수점 주문, 정정 주문, 서버측 조건주문(손절) 위임.

**M7 — AI 단타 모델 (진행 중)**
- 목표: 장 흐름·뉴스·과거 데이터를 보고 정해진 한도 안에서 사고파는 모델. 국내장만, 당일 매매.
- 모델 코드·가중치는 별도 private 저장소(stock-bot-model)에 두고, 이 저장소에는 연결 지점만 둔다
  (전략 YAML `strategy: "패키지.모듈:클래스"`). 학습은 장 마감 뒤 하루 한 번, 기존 모델보다 나을 때만 교체.
- 1단계 (완료): 당일 청산 설정 — 전략 YAML `intraday.flatten` (기본 꺼짐).
  - 마감 entry_cutoff_minutes(30) 전부터 신규 매수 안 함, flatten_minutes(20) 전부터 미체결 매수 취소 + 보유 전량 매도.
    매도가 2분 넘게 안 되면 현재가로 다시 낸다.
  - 마감 시각: 국내는 장 운영 정보의 정규장 종료(조기 마감 반영), 실패 시 15:30. 미국은 뉴욕 16:00.
  - 청산 매도(`OrderRequest.liquidation`)는 일 주문 수 한도에서만 빠진다. 킬스위치·종목 상태·장 시간 확인은 그대로.
  - 백테스트도 같은 규칙: 청산 구간 봉에서 전량 매도 주문 → 다음 봉 시가 체결. 정규장 시작 전 봉의 매수는 막는다.
- 2단계 (완료): 모델 학습용 시장 데이터 수집 `stockbot sync-market` → `data/market.db` (거래 DB 와 분리).
  - 지수 1분봉·일봉: 종목 캔들 수집기 재사용. 지수 1분봉 시각도 종목 봉처럼 '봉 종료 시각'(09:01 ~ 15:30)이라 그대로 저장.
    문서에는 시작 시각으로 적혀 있었으나 2026-12-08 첫 실수집에서 종료 시각으로 확인.
  - 일별 시계열(종목 투자자별·프로그램매매, 시장 투자자별 매매대금)은 원본 JSON 으로 보관, 마지막 날짜에서 7일 겹쳐 덮어씀.
  - 랭킹은 스냅숏으로 쌓고, 거래대금 상위 종목을 수급 수집 대상(유니버스)으로 쓴다.
  - 학습 대상 종목은 날짜별 순위로 고른다 (`data/universe.py`). 오늘 순위로 과거를 고르면 지금 잘나가는 종목만 보게 돼
    성적이 부풀려지므로, D 일 대상 = 직전 5거래일 평균 거래대금(일봉 종가×거래량) 상위 N. 후보는 상장 목록
    (`/api/v1/stocks/all`, 보통 주식, `listed_stocks` 표)의 전 종목 일봉.
  - 1분봉은 3년 동안 한 번이라도 상위 N 에 든 종목을 자주 든 순서로 받는다. 첫 수집은 여러 밤 걸리므로
    `--deadline` 으로 새 종목 시작을 멈추고 다음 실행이 이어 받는다 (기본 22:20, 다른 봇이 돌고 있으면 캐시 토큰 만료 50분 전이 더 이르면 그때. 봇의 재발급과 겹치지 않게).
    종목 1분봉은 08:00~20:00 하루 720개라 종목당 약 70만 봉, 한 번에 하나씩 받으면 초당 약 5회 호출로 종목당 약 11분
    (2026-12-08 실측). `--concurrency 3` 으로 종목 3개를 동시에 받아 분봉 한도(초당 14회) 가까이 쓴다.
  - 남은 편향: 상장 목록이 현재 상장 종목만이라 3년 사이 상장폐지된 종목은 빠진다 (거래대금 상위 종목은 드묾).
- 3단계 (뼈대 완료, private 저장소): 5분봉 특징값·LightGBM 기준 모델·비용 포함 walk-forward·챔피언/도전자·
  실전 준비 판정·전략 플러그인. 합성 데이터 테스트만 했고 실데이터 학습은 아직.
- 페이퍼 기간은 정하지 않는다. 준비 판정 기준을 다 만족할 때까지 계속 돌리고, 실거래 전환은 사람이 결정.
- 다음: 실데이터 수집·첫 학습 → 모델 페이퍼 → 장중 지수 피드, 뉴스·공시 점수화.

## 12. 결정이 필요한 사항

| 질문 | 기본 가정 |
|---|---|
| 첫 대상 시장 | 국내 주식(정규장) |
| 매매 스타일 (데이트레이딩 / 스윙 / 리밸런싱) | 분봉 기반 스윙, 당일 청산 옵션 |
| 운용 종목 수 | 10~30 종목 |
| 구동 환경 | 고정 IP Linux VPS + Docker |
| 시간외(프리/애프터마켓) 거래 | 사용 안 함 |
| 조건주문(OCO/OTO) 활용 | 2단계에서 손절·익절을 서버측 조건주문으로 위임하는 방안 검토 (봇 다운 시에도 보호) |

---

※ 이 문서는 소프트웨어 설계이며 투자 조언이 아니다. 전략의 수익성은 보장되지 않으며, 실거래 전 백테스트와 페이퍼 트레이딩으로 충분히 검증해야 한다.
