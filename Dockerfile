FROM ghcr.io/astral-sh/uv:0.11.6 AS uv
FROM python:3.12-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --compile-bytecode

FROM python:3.12-slim
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY companion /app/companion
RUN mkdir /state /downloads && chown 1000:1000 /state /downloads
USER 1000:1000
ENV PYTHONDONTWRITEBYTECODE=1 TOKEN_FILE=/run/secrets/transfer_token
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s CMD ["/app/.venv/bin/python","-c","import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health',timeout=3).read()"]
ENTRYPOINT ["/app/.venv/bin/python","-m","companion.server"]
