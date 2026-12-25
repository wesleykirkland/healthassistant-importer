# healthassistant-importer: documents -> Health Assistant, with a confirmation screen.
# See README.md. Build with `mise run image`: it passes mise.toml's Python and uv versions and
# VERSION, which a release sets from its tag. A plain `docker build` uses these defaults
# (a test keeps uv's equal to mise.toml; any Python the project supports will do).
ARG PYTHON_VERSION=3.15.3
ARG UV_VERSION=0.14.0

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM python:${PYTHON_VERSION}-slim AS build
ARG VERSION=0.0.0.dev0
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}
WORKDIR /app
# Dependencies first (cached across source changes), exactly as uv.lock pins them.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:${PYTHON_VERSION}-slim
ARG VERSION=0.0.0.dev0
LABEL org.opencontainers.image.title="healthassistant-importer" \
      org.opencontainers.image.description="Reads medical documents and imports what you confirm into Health Assistant" \
      org.opencontainers.image.source="https://github.com/wesleykirkland/healthassistant-importer" \
      org.opencontainers.image.licenses="GPL-3.0-only" \
      org.opencontainers.image.version="${VERSION}"
# poppler reads a PDF's text layer and renders scans; tesseract reads the scans.
RUN apt-get update \
    && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin importer
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HA_IMPORTER_CONFIG=/config/config.toml
USER 10001
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import sys,urllib.request as u; sys.exit(0 if u.urlopen('http://127.0.0.1:8765/healthz', timeout=5).status == 200 else 1)"]
ENTRYPOINT ["ha-importer"]
# In a container the app listens on every interface: publish it on 127.0.0.1 only
# (`-p 127.0.0.1:8765:8765`), and list any other name you reach it by in allowed_hosts.
CMD ["serve", "--host", "0.0.0.0"]
