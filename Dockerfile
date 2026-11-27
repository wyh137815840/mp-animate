FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PYTHONPATH=/app \
    ANIME115_DATA_DIR=/data \
    PORT=8095

WORKDIR /app

RUN pip install --no-cache-dir \
    fastapi>=0.110.0 \
    uvicorn>=0.29.0 \
    httpx>=0.27.0 \
    p115client \
    tzdata

COPY plugins.v2 /app/plugins.v2
COPY standalone /app/standalone
COPY package.v2.json README.md /app/

EXPOSE 8095

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8095/health', timeout=3)" || exit 1

CMD ["python", "-m", "standalone", "serve"]
