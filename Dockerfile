# The publishing service (MCP and HTTP API) with its render tools. Keep it off the
# internet: visitors only ever need the web image in web/.
FROM python:3.13-slim-trixie
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
RUN apt-get update -q \
    && apt-get install -qy --no-install-recommends \
        pandoc imagemagick ffmpeg poppler-utils ghostscript libheif-plugin-libde265 \
        chromium-headless-shell fonts-lato fonts-noto-core fonts-noto-color-emoji tini \
    && rm -rf /var/lib/apt/lists/*
LABEL org.opencontainers.image.source=https://github.com/miguelarios/hermes-artifacts \
      org.opencontainers.image.url=https://github.com/miguelarios/hermes-artifacts \
      org.opencontainers.image.title=hermes-artifacts-api \
      org.opencontainers.image.description="Publishes artifact pages over MCP and HTTP" \
      org.opencontainers.image.licenses=MIT
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON=/usr/local/bin/python3 \
    uv sync --locked --no-dev --no-editable --no-cache --compile-bytecode
RUN useradd --uid 1000 --create-home app && install -d -o app -g app /data
USER app
# Chromium's own sandbox needs privileges this container should not have. It only prints
# our viewer pages, whose policy allows no script but ours, with other addresses blocked.
# (Turning scripts off entirely breaks printing.) An exploit in a document would still
# get this container's access to the data, as through any of the other render tools.
ENV PATH=/opt/venv/bin:$PATH HOME=/tmp PYTHONUNBUFFERED=1 DATA_DIR=/data \
    PDF_BROWSER=chromium-headless-shell PDF_BROWSER_SANDBOX=off
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]
# Chromium leaves processes behind when it exits. Something has to collect them, or they
# pile up until the container may not start any more. A normal stop still exits with 0.
ENTRYPOINT ["tini", "-e", "143", "--"]
CMD ["hermes-artifacts", "serve", "--host", "0.0.0.0"]
