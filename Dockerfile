FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# curl — Coolify 헬스체크가 컨테이너 안에서 curl/wget으로 찌름 (slim엔 둘 다 없음)
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# 의존성 먼저 (레이어 캐시)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 5000

# 단일 프로세스 — 인메모리 상태 + WebSocket 때문에 멀티워커 금지.
CMD ["python", "app.py"]
