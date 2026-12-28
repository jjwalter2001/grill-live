FROM ghcr.io/astral-sh/uv:0.12.17 AS uv

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GRILL_DB_PATH=/app/data/grill_live.db \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 3000 grill \
    && useradd -u 1000 -g 3000 -m -s /usr/sbin/nologin grill

WORKDIR /app

COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock VERSION ./
RUN uv sync --frozen --no-dev --no-install-project

COPY grill_live/ ./grill_live/
COPY static/ ./static/

RUN mkdir -p /app/data && chown -R 1000:3000 /app

USER 1000:3000

EXPOSE 8880

HEALTHCHECK --interval=60s --timeout=10s --retries=3 --start-period=15s \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://localhost:8880/healthz').status == 200 else 1)"

CMD ["uvicorn", "grill_live.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8880"]
