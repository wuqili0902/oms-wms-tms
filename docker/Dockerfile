# Stage 1: Builder
FROM python:3.12-slim AS builder

WORKDIR /build

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
COPY src/ ./src/
COPY alembic/ ./alembic/
COPY alembic.ini .

# PyPI 索引源可构建期覆盖:国内云主机的国际出口常常极慢(实测某腾讯云机器
# pypi.org 仅 ~19 KB/s,pip 下载 numpy 挂 30 分钟无进展)。在 deploy/.env 设
# PIP_INDEX_URL 指向国内镜像,deploy.sh 会自动透传。pip 原生识别 PIP_INDEX_URL
# 环境变量;ARG 的值在同一 stage 的 RUN 中即为环境变量。
ARG PIP_INDEX_URL=https://pypi.org/simple

RUN pip install --no-cache-dir --upgrade pip setuptools wheel && \
    pip install --no-cache-dir .

# Stage 2: Runtime
FROM python:3.12-slim AS runtime

WORKDIR /app

# Install runtime dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

# Copy installed packages from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy application code
COPY src/ ./src/
COPY alembic/ ./alembic/
COPY alembic.ini .
COPY pyproject.toml .
COPY docker/scripts/entrypoint.sh /entrypoint.sh
COPY docker/scripts/entrypoint-celery-worker.sh /entrypoint-celery-worker.sh
COPY docker/scripts/entrypoint-celery-beat.sh /entrypoint-celery-beat.sh

# Create non-root user
RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app && chmod +x /entrypoint.sh
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/v1/health')" || exit 1

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"]
