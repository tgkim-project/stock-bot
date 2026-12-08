# stock-bot

토스증권 Open API 기반 주식 자동매매 봇. 설계는 [docs/DESIGN.md](docs/DESIGN.md) 참고.

> 현재 단계: **M5 (운영)** 완료
> - M1: 설정, 토스 API 클라이언트(인증·호출 한도·재시도·조회 API), `stockbot check`
> - M2: 과거 캔들 증분 수집(SQLite), N분봉 리샘플링, 장 운영 정보
> - M3: 전략 인터페이스, 예제 전략(이동평균 교차), 백테스트 엔진·성과 지표, `stockbot backtest`
> - M4: 웹소켓 실시간 시세, 실시간 봉 피드, 페이퍼 브로커, 리스크 규칙·킬스위치, OMS(주문 기록)·잔고 대사, `stockbot paper`
> - M5: 텔레그램 알림·명령, 킬스위치 자동 취소·해제, 일일 리포트·DB 백업, heartbeat, Docker
>
> **실제 주문(토스 주문 생성·정정·취소 API)은 아직 없다.** 페이퍼 트레이딩은 실시간 시세로 가상 체결만 한다 (M6 에서 실거래).

## 준비

1. Python 3.12 이상 (개발 환경 3.13)
2. 토스증권 WTS > 설정 > Open API 에서 `client_id` / `client_secret` 발급
3. 같은 화면의 **허용 IP 관리**에 봇을 실행할 PC/서버의 공인 IP 등록 (미등록 IP 는 403)
4. 국내 주식 주문을 하려면 토스증권 앱의 거래소 설정이 **통합(SOR)** 이어야 함

## 설치

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy .env.example .env   # 값 채우기
```

## 연결 점검

```powershell
.venv\Scripts\stockbot check
```

토큰 발급, 계좌 조회, 장 운영 정보, 시세, 보유 주식, 매수 가능 금액, 수수료, 웹소켓 구독을 **조회만** 해서 확인한다.
처음 실행하면 계좌 목록이 출력되니 그중 사용할 `accountSeq` 를 `.env` 의 `TOSS_ACCOUNT_SEQ` 에 넣는다.

> 토큰은 클라이언트당 1개만 유효하다. 새로 발급하면 이전 토큰이 즉시 무효화되므로,
> 같은 `client_id` 로 봇을 여러 개 띄우지 말 것. 토큰은 `data/token.json` 에 캐시되어 재사용된다.

## 과거 데이터 수집

```powershell
# 일봉 (기본 5년) / 1분봉 (기본 30일). 이미 받은 구간은 건너뛰고 새 봉만 받는다.
.venv\Scripts\stockbot sync-data 005930 000660 AAPL --interval 1d
.venv\Scripts\stockbot sync-data 005930 --interval 1m --since 2026-11-01

# 저장된 봉 보기. 분봉은 1분봉을 리샘플링한다 (1m 2m 3m 5m 10m 15m 20m 30m 60m, 1d)
.venv\Scripts\stockbot bars 005930 --timeframe 5m --limit 20
```

- 데이터는 `data/stockbot.db` (SQLite) 에 저장된다. 수정주가 기준.
- 진행 중인 봉은 저장하지 않는다. 일봉은 다음 날부터 저장된다.
- 액면분할 등으로 수정주가가 바뀌면 자동으로 감지해서 그 종목을 처음부터 다시 받는다.
- 국내 1분봉은 2022-11-23 이후만 제공된다.

### 모델 학습용 시장 데이터 (M7)

```powershell
.venv\Scripts\python.exe -m stockbot.main sync-market --top 30 --candles
```

- 지수 KOSPI·KOSDAQ 일봉·1분봉, 시장 투자자별 매매대금, 랭킹(거래대금·상승·하락) → `data/market.db`
- 대상 종목(`--symbols` + 거래대금 상위 `--top`, 투자 유의 제외)의 투자자별 매매동향·프로그램매매 → `data/market.db`
- `--candles`: 대상 종목 1분봉 → `data/market.db` (양이 많아 매일 백업되는 거래 DB 와 분리)
- `--listed-daily`: KOSPI·KOSDAQ 보통 주식 목록과 전 종목 일봉 → `data/market.db`
- `--pit-top N`: 날짜별 거래대금 상위 N 에 한 번이라도 든 종목도 대상. 순위는 그날 아침에 알 수 있던 값
  (직전 5거래일 평균 거래대금, `stockbot/data/universe.py`)이라 '오늘 잘나가는 종목만 과거로 보는' 편향이 없다.
  자주 든 종목부터 받는다.
- `--deadline HH:MM`: 이 시각(KST)이 지나면 다음 종목을 시작하지 않는다. 받다 만 과거치는 다음 실행이 이어 받는다.
- `--concurrency N`: 종목 일봉·종목별 수집을 N 종목씩 동시에 한다 (1~8, 기본 1). 요청을 하나씩 보내면 응답 대기 때문에
  분봉 한도(초당 14회)의 절반도 못 쓴다. 한도는 앱 키 단위라 다른 봇이 장중일 때는 1 로 둔다.

```powershell
.venv\Scripts\python.exe -m stockbot.main sync-market --listed-daily --pit-top 200 --since 2022-11-23 --candles --deadline 22:20 --concurrency 3
```

- 조회 API 만 쓴다. 다른 봇이 돌고 있을 때는 토큰 캐시(`data/token.json`)가 살아 있을 때만 실행 (클라이언트당 토큰 1개).
- 모델 자체는 별도 private 저장소(stock-bot-model)에 있고 전략 플러그인으로 연결한다.

## 백테스트

```powershell
# 전략 설정의 종목 데이터를 먼저 받아 둔다 (분봉 전략이면 --interval 1m)
.venv\Scripts\stockbot sync-data 005930 000660 --interval 1d
.venv\Scripts\stockbot backtest config/strategies/sma_cross.yaml --since 2023-01-01 --trades 20
```

- 신호는 봉이 끝난 뒤 나오고 **다음 봉 시가**에 체결된다 (같은 봉 종가 체결 같은 미래 참조 없음).
- 수수료·매도세·슬리피지는 `config/settings.yaml` 의 `backtest.costs` (통화별 추정치).
- 출력: 총 수익률, CAGR, MDD, 샤프 비율, 승률, 수수료, 보유 구간 비율, 종목별 단순 보유 비교, 최근 체결.
- 한 번에 한 통화(국내 또는 미국)만. 수량은 정수 주.

### 전략 만들기

`config/strategies/*.yaml`:

```yaml
name: sma_kr              # 영문/숫자/_ 1~16자 (나중에 주문 ID 접두사)
strategy: sma_cross       # 등록된 전략 키, 또는 "패키지.모듈:클래스"
timeframe: 1d             # 1d / 1m 3m 5m 10m 15m 30m 60m ...
symbols: ["005930", "000660"]   # 종목 코드는 반드시 따옴표로 (000660 → 숫자 432 로 읽힘)
params: {fast: 5, slow: 20, weight: 0.1}
intraday:                 # 당일 청산 (생략하면 꺼짐)
  flatten: true           # 켜기/끄기
  flatten_minutes: 20     # 마감 N분 전부터 미체결 매수 취소 + 보유 전량 매도
  entry_cutoff_minutes: 30  # 마감 N분 전부터 신규 매수 안 함
```

당일 청산을 켜면 백테스트·페이퍼·실거래 모두 같은 규칙으로 돈다. 마감 시각은 국내는 토스 장 운영 정보(조기 마감 반영),
미국은 뉴욕 16:00. 청산 매도는 일 주문 수 한도에서 빠지지만 킬스위치·종목 상태 확인은 그대로 받는다.
백테스트에서는 정규장 시작 전 봉의 매수도 막으므로 분봉 전략에만 쓴다 (일봉 전략에 켜면 매수가 나가지 않는다).

코드는 `stockbot.strategy.Strategy` 를 상속해 `on_bar(bar, ctx)` 에서 `Signal(symbol, target_weight=...)` 목록을 돌려주면 된다.
`ctx.history(symbol, n)` 은 방금 완성된 봉까지만 준다. 예제: `src/stockbot/strategy/sma_cross.py`.

## 페이퍼 트레이딩

```powershell
.venv\Scripts\stockbot paper config/strategies/sma_cross.yaml               # Ctrl+C 로 종료
.venv\Scripts\stockbot paper config/strategies/sma_cross.yaml --minutes 60  # 60분 뒤 종료
.venv\Scripts\stockbot paper config/strategies/sma_cross.yaml --reset --cash 5000000
```

- 실시간 시세로 전략을 돌리고 **가상으로 체결**한다. 토스 주문 API 는 호출하지 않는다 (조회·시세만).
- 봉: 1분마다 REST 1분봉을 받아 완성된 봉만 전략에 넘긴다 (N분봉은 리샘플링). 현재가는 웹소켓 체결.
- 체결: 장 운영 시간에만, 최신 체결가 ± 슬리피지, 수수료·세금 반영. 국내는 정규장만, 미국은 뉴욕 09:30~16:00.
- 페이퍼 계좌(초기 현금·주문·체결)는 `data/stockbot.db` 에 남아 다음 실행에서 이어진다. `--reset` 으로 초기화.
- 한 번에 한 시장(국내 또는 미국) 종목만. 토큰은 클라이언트당 1개이므로 **봇을 동시에 여러 개 띄우지 말 것**.

### 리스크 규칙과 킬스위치

`config/settings.yaml` 의 `risk` 참고. 주문 전에 다음을 검사하고 하나라도 걸리면 주문하지 않는다.

| 규칙 | 기본값 |
|---|---|
| 허용 종목 | 전략 설정의 symbols 만 |
| 장 운영 시간 | 국내 정규장 / 미국 정규장 |
| 종목 상태 | 거래정지·상장폐지·투자경고·VI 등이면 거부 (하루 한 번 조회, 조회 실패 시에도 거부) |
| 매수 1건 / 종목 비중 / 총 투자 | 평가자산의 10% / 20% / 90% |
| 1건 금액 | 9,900만 원 / 70,000 USD 미만 |
| 일일 손실 | 당일 -2% 면 신규 매수 중단 (매도는 허용) |
| 주문 횟수 | 분당 20건, 하루 200건 |
| 지정가 이탈 | 현재가 ±5% 초과 시 거부 |

**킬스위치**: `data/KILL` 파일이 있으면 모든 신규 주문을 막는다. 켜는 방법은 셋이다.
- 직접 파일을 만든다 (`New-Item data/KILL`).
- 텔레그램으로 `/stop [사유]` 을 보낸다.
- 봇이 주문 결과 불명, 잔고 불일치, 시세 조회 연속 실패, 브로커 주문 거부 연속 N회를 감지하면 스스로 켠다.

켜지는 순간 미체결 주문을 모두 취소하고 알린다 (`ops.cancel_open_on_kill`).
해제는 사람만 한다. 원인을 확인한 뒤 텔레그램 `/resume` 을 보내거나 파일을 지운다 (봇은 스스로 지우지 않는다).

## 운영 (알림·리포트·Docker)

### 텔레그램 알림과 명령

1. 텔레그램 `@BotFather` 에게 `/newbot` → 받은 토큰을 `.env` 의 `TELEGRAM_BOT_TOKEN` 에 넣는다.
2. 만든 봇에게 아무 메시지나 보낸 뒤 `stockbot telegram` 실행 → 표시되는 `TELEGRAM_CHAT_ID` 를 `.env` 에 넣는다.
3. 다시 `stockbot telegram` → 테스트 메시지가 오면 끝.

```powershell
.venv\Scripts\stockbot telegram
```

- 알림: 시작·종료 요약, 신호와 주문 결과, 체결, 킬스위치 작동·해제, 잔고 불일치, 시세 조회 실패·복구,
  장중 봉 끊김(`ops.stale_bar_minutes`), 일일 리포트.
- 명령 (`.env` 의 chat_id 에서 온 것만, 5분 넘게 지난 명령은 무시):
  `/status` 상태, `/positions` 보유, `/report` 오늘 현황, `/stop [사유]` 킬스위치, `/resume` 해제, `/help`.
- 토큰·chat_id 가 없으면 알림 없이 그대로 동작한다. 텔레그램이 안 돼도 매매 루프는 멈추지 않는다.
- 한 봇 토큰으로 명령을 받는 프로세스는 하나여야 한다. 봇이 돌고 있을 때 `stockbot telegram` 의 chat_id 찾기는 충돌한다.

### 일일 리포트와 백업

장이 닫히는 순간(국내 정규장 마감, 미국 뉴욕 16:00) 그날의 자산 변화, 실현손익, 비용, 주문·체결 수, 보유 종목을
DB(`daily_results`)에 저장하고 알린다. 같은 때 `data/backup/stockbot-YYYYMMDD.db` 로 DB 를 백업한다 (최근 `ops.backup_keep` 개).

```powershell
.venv\Scripts\stockbot report config/strategies/sma_cross.yaml --days 30
```

- "하루"는 시장 현지 날짜다 (미국 종목은 뉴욕 날짜). 일일 손실 한도와 하루 주문 수도 같은 기준.
- 시작 자산은 그날 봇이 처음 본 평가자산이다 (장 중간에 켰으면 그 시점부터).

### Docker (상시 구동)

고정 IP 서버(VPS 등)에서 계속 돌릴 때:

```bash
cp .env.example .env        # 값 채우기
sudo chown -R 1000:1000 data   # 컨테이너 사용자(uid 1000)가 쓸 수 있게
docker compose up -d --build
docker compose logs -f
```

- 실행 명령은 `docker-compose.yml` 의 `command` (기본: `paper config/strategies/sma_cross.yaml`).
- `data/` 는 볼륨이라 DB·토큰·킬스위치가 재시작 후에도 남는다. `restart: unless-stopped`.
- `docker compose down` 은 SIGTERM 을 보내고, 봇은 Ctrl+C 와 같이 요약·알림을 보낸 뒤 끝낸다.
- 봇이 매 주기 `data/heartbeat` 를 갱신하고, 15분 넘게 멈추면 HEALTHCHECK 가 unhealthy 로 표시한다.
- 서버 IP 를 토스 **허용 IP** 에 등록해야 한다. PC 와 서버에서 **동시에 돌리지 말 것** (토큰이 서로를 무효화).

## 실거래 (M6) — 실제 돈이 움직인다

`stockbot live` 는 토스 주문 API 로 **실제 주문**을 낸다. 두 가지가 모두 있어야 시작한다:

1. `config/settings.yaml` 의 `live.enabled: true`
2. 실행 옵션 `--i-understand-real-money`

```powershell
.venv\Scripts\python -m stockbot.main live config/strategies/live_example.yaml --i-understand-real-money
.venv\Scripts\python -m stockbot.main report config/strategies/live_example.yaml --live
```

- 전략 파일은 `config/strategies/live_example.yaml` 을 복사해 **종목을 직접 고른다** (예시는 비어 있어 그대로는 실행되지 않는다).
- 한도 (`live:`): 봇 예산(봇 장부의 초기 현금) 100만 원, 하루 ≤ 10건, 종목 ≤ 2개.
  1건 금액 상한은 따로 적지 않으면 예산과 같다 (`live.max_order_value` 로 통화별 지정 가능).
  금액·횟수 한도는 `risk:` 와 겹치면 작은 쪽을 쓴다. 비율 한도는 `live.max_order_pct` / `max_position_pct`
  (기본 100% = 예산 전부까지)가 `risk:` 값을 대신한다. 총 투자 비중(`risk.max_gross_pct` 90%)과
  당일 손실 한도(`risk.daily_loss_pct` 2%)는 그대로 걸린다.
- 시장가 신호는 **즉시 체결되는 지정가**로 낸다: 매수 현재가 +0.3%, 매도 -0.3% (호가 단위·상하한가 안). 남은 수량은 당일 유효.
- 계좌의 다른 돈과 종목은 건드리지 않는다. 시작할 때 전략 종목을 봇 밖에서 들고 있으면 그 수량은 대사에서 뺀다.
  계좌 수량이 봇 장부보다 적으면(봇이 산 주식을 직접 팔았으면) 킬스위치를 켜고 멈춘다.
- 체결은 웹소켓 주문 이벤트(`personal:order`)로 받고, 매 주기 열린 주문을 조회해 놓친 이벤트를 메운다.
  같은 잔고 불일치가 2번 연속이면 킬스위치.
- 주문 전송 결과를 모르면(네트워크·서버 오류) 같은 `clientOrderId` 로 재전송하고(10분 멱등), 그래도 모르면
  주문을 UNKNOWN 으로 두고 킬스위치를 켠다. 재시작하면 같은 종목·수량·가격의 주문을 찾아 맞춘다.
- 실거래 중에는 같은 PC·서버에서 페이퍼를 따로 돌리지 말 것 (토큰이 서로를 무효화한다).

## 테스트

```powershell
.venv\Scripts\python -m pytest
```

## 주의

이 프로젝트는 소프트웨어이며 투자 조언이 아니다. 실거래 전 백테스트와 페이퍼 트레이딩으로 충분히 검증할 것.
