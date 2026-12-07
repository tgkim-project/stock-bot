# stock-bot

토스증권 Open API 기반 주식 자동매매 봇. 설계는 [docs/DESIGN.md](docs/DESIGN.md) 참고.

> 현재 단계: **M2 (데이터)** 완료
> - M1: 설정, 토스 API 클라이언트(인증·호출 한도·재시도·조회 API), `stockbot check`
> - M2: 과거 캔들 증분 수집(SQLite), N분봉 리샘플링, 장 운영 정보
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

## 테스트

```powershell
.venv\Scripts\python -m pytest
```

## 주의

이 프로젝트는 소프트웨어이며 투자 조언이 아니다. 실거래 전 백테스트와 페이퍼 트레이딩으로 충분히 검증할 것.
