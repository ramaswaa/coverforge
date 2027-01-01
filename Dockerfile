FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 COVERFORGE_ROOT=/app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --extra claude
COPY src src
COPY db db
COPY products products
RUN uv sync --frozen --no-dev --no-editable --extra claude
RUN useradd --system --uid 10001 coverforge
USER 10001
ENTRYPOINT ["/app/.venv/bin/coverforge"]
