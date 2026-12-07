# stock-bot

토스증권 Open API 기반 주식 자동매매 봇. 설계는 [docs/DESIGN.md](docs/DESIGN.md) 참고.

> 현재 단계: **M3 (백테스트)** 완료
> - M1: 설정, 토스 API 클라이언트(인증·호출 한도·재시도·조회 API), `stockbot check`
> - M2: 과거 캔들 증분 수집(SQLite), N분봉 리샘플링, 장 운영 정보
> - M3: 전략 인터페이스, 예제 전략(이동평균 교차), 백테스트 엔진·성과 지표, `stockbot backtest`
>
> 주문 생성·정정·취소 기능은 아직 없다.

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

토큰 발급, 계좌 조회, 장 운영 정보, 시세, 보유 주식, 매수 가능 금액, 수수료를 **조회만** 해서 확인한다.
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
```

코드는 `stockbot.strategy.Strategy` 를 상속해 `on_bar(bar, ctx)` 에서 `Signal(symbol, target_weight=...)` 목록을 돌려주면 된다.
`ctx.history(symbol, n)` 은 방금 완성된 봉까지만 준다. 예제: `src/stockbot/strategy/sma_cross.py`.

## 테스트

```powershell
.venv\Scripts\python -m pytest
```

## 주의

이 프로젝트는 소프트웨어이며 투자 조언이 아니다. 실거래 전 백테스트와 페이퍼 트레이딩으로 충분히 검증할 것.
