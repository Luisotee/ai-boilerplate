# Base images are pinned by digest: a mutable tag would let a compromised or
# mis-published upstream image run as root at build time and poison the venv and
# runtime image. `uv` carries an exact version too. The monthly
# .github/workflows/dependency-refresh.yml job re-resolves these digests, so a
# security rebuild arrives without waiting for a manual edit; bump the tags
# themselves by hand in a reviewed PR.

# Stage 1: Build dependencies
FROM python:3.11-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS builder

# Install uv
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /uvx /bin/

WORKDIR /app

# Install the optional [docling] extra at build time.
# Default: false — LlamaParse is the primary parser and doesn't need Docling.
# Set INSTALL_DOCLING=true to bundle Docling as a local fallback.
ARG INSTALL_DOCLING=false
# Set BOT=<name> to build the image for bots/<name> instead of core.
ARG BOT=

# Build context is the repo root (see docker-compose.yml). The allowlist in
# Dockerfile.dockerignore keeps only the core and the selected bot's
# pyproject/lock/README/license/src.
WORKDIR /app
RUN mkdir -p /app/packages/ai-api /app/bots
COPY packages/ai-api/pyproject.toml packages/ai-api/uv.lock packages/ai-api/README.md /app/packages/ai-api/
COPY packages/ai-api/src /app/packages/ai-api/src

# Copy the selected bot (if any) from the filtered context. The mount is the
# whole context, so a checkout without bots/ still builds.
RUN --mount=type=bind,target=/ctx \
    if [ -n "$BOT" ]; then \
      mkdir -p /app/bots && cp -a "/ctx/bots/$BOT" "/app/bots/$BOT"; \
    fi

# Install dependencies. The bot pyproject pulls ai-api from ../../packages/ai-api.
RUN if [ "$BOT" != "" ]; then \
      PROJECT=/app/bots/$BOT; \
    else \
      PROJECT=/app/packages/ai-api; \
    fi; \
    if [ "$INSTALL_DOCLING" = "true" ]; then \
      UV_PROJECT_ENVIRONMENT=/app/.venv uv sync --frozen --no-dev --extra docling --project "$PROJECT"; \
    else \
      UV_PROJECT_ENVIRONMENT=/app/.venv uv sync --frozen --no-dev --project "$PROJECT"; \
    fi

# Stage 2: Runtime
FROM python:3.11-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS runtime

# Re-declare the build arg so the runtime stage can reference it.
ARG INSTALL_DOCLING=false

# Install system dependencies.
# - ffmpeg: audio processing for pydub (TTS/STT) — always needed.
# - poppler-utils: pdftotext / pdfinfo, the stand-in reader for chat PDFs
#   (pdf_standin.py) — always needed (Docling uses it too).
# - tesseract-ocr, libmagic1: only needed by Docling fallback.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      poppler-utils \
    && if [ "$INSTALL_DOCLING" = "true" ]; then \
         apt-get install -y --no-install-recommends \
           tesseract-ocr \
           libmagic1; \
       fi \
    && rm -rf /var/lib/apt/lists/*

# Copy uv for runtime
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /uvx /bin/

# Non-root user (uid/gid 1000), created before the application files are copied.
# Writable paths:
# - /app: the working directory (some libraries drop files in the cwd)
# - /app/knowledge_base: PDF uploads (the knowledge-base-data volume)
# - /home/appuser/.cache: model caches — Docling pulls its layout/OCR models from
#   Hugging Face on first parse (HF_HOME), EasyOCR into EASYOCR_MODULE_PATH, and
#   tiktoken caches its encoding (TIKTOKEN_CACHE_DIR). docker-compose mounts the
#   model-cache volume here on the worker so they survive container recreation.
# A NEW named volume inherits this ownership on first mount; an EXISTING one keeps
# its old (root) owner and must be chowned once — see CLAUDE.md.
RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/knowledge_base /home/appuser/.cache \
    && chown appuser:appuser /app /app/knowledge_base /home/appuser/.cache

WORKDIR /app

# Code and dependencies stay root-owned (read-only for appuser)
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/packages/ai-api/src /app/packages/ai-api/src
COPY --from=builder /app/bots /app/bots

# Set environment variables
ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1
ENV HOME=/home/appuser
ENV HF_HOME=/home/appuser/.cache/huggingface
ENV EASYOCR_MODULE_PATH=/home/appuser/.cache/easyocr
ENV TIKTOKEN_CACHE_DIR=/home/appuser/.cache/tiktoken

USER appuser

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

# Default command (API server)
CMD ["uvicorn", "ai_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
