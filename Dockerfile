# syntax=docker/dockerfile:1
FROM python:3.13-slim

LABEL org.opencontainers.image.title="hermes-openrouter-live-voice" \
      org.opencontainers.image.description="Realtime, interruptible voice for Hermes Agent profiles via OpenRouter Realtime" \
      org.opencontainers.image.source="https://github.com/sanderkooger/hermes-openrouter-live-voice" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8787 \
    PERSONAS_DIR=/app/personas \
    CLIENT_DIR=/app/client

WORKDIR /app

# All dependencies are pure Python or ship wheels: no compiler toolchain is installed.
# The source is copied to a scratch dir, installed, and removed in the same layer.
RUN --mount=type=bind,source=pyproject.toml,target=/src/pyproject.toml \
    --mount=type=bind,source=README.md,target=/src/README.md \
    --mount=type=bind,source=sidecar,target=/src/sidecar \
    cp -r /src /build \
    && pip install --no-cache-dir /build \
    && rm -rf /build \
    && useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin hermesvoice

COPY client ./client
COPY personas ./personas

USER 10001:10001
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os,sys,urllib.request as u; sys.exit(0 if u.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8787')+'/healthz', timeout=3).status == 200 else 1)"]

CMD ["python", "-m", "sidecar.main"]
