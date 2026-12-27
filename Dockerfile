FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --compile-bytecode
COPY holdover ./holdover
# Compile now: at a tenth of a CPU, doing it on every start is slow.
RUN python -m compileall -q holdover /usr/local/lib/python3.13 || true
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER nobody
CMD ["python", "-m", "holdover"]
