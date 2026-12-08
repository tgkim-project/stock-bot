# stock-bot 실행 이미지 (페이퍼 트레이딩 상시 구동용)
#   docker compose up -d --build      (docker-compose.yml 참고)
# 비밀값(.env)은 이미지에 넣지 않는다. compose 의 env_file 로 실행 시에만 전달한다.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=KST-9

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install . \
    && useradd --create-home --uid 1000 bot \
    && mkdir -p /app/data \
    && chown bot:bot /app/data

COPY config ./config

USER bot
VOLUME ["/app/data"]

# 운영 루프가 매 주기(1분, 일봉 전략은 5분) data/heartbeat 를 갱신한다. 15분 넘게 멈추면 unhealthy.
HEALTHCHECK --interval=2m --timeout=10s --start-period=5m --retries=3 \
    CMD python -c "import os,sys,time; sys.exit(0 if time.time() - os.path.getmtime('/app/data/heartbeat') < 900 else 1)"

ENTRYPOINT ["stockbot"]
CMD ["paper", "config/strategies/sma_cross.yaml"]
